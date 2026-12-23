"""Tests for routing Feishu ``/ai`` Chat tabs into an Agent Workspace.

These cover the managed-workspace execution path added so assistant-created
/ai sessions render under an Agent Workspace instead of the bare Terminal/cwd
list. The legacy standalone-tab path (driven by the injected ``tab_creator``
seam) keeps its own coverage in ``test_feishu_ai_command.py``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

from claude_hub.models import AgentType
from claude_hub.services import env_preset_resolver as resolver_module
from claude_hub.services.env_presets import EnvPresetManager
from claude_hub.services.feishu_ai_command import FeishuAiCommandService
from claude_hub.services.feishu_ai_command_models import (
    DEFAULT_AI_COMMAND_WORKSPACE_NAME,
    FeishuAiCommandConfig,
    parse_ai_command,
)
from claude_hub.services.feishu_user_client import FeishuUserMessage
from claude_hub.services.proxy_rules import with_proxy_env_aliases
from claude_hub.services.terminal_runtime.defaults import DEFAULT_CLAUDE_LAUNCH_ENV


def _message(message_id: str = "om_ws_1", thread_id: str | None = None) -> FeishuUserMessage:
    return FeishuUserMessage(
        message_id=message_id,
        chat_id="oc_ws_chat",
        sender_open_id="ou_owner",
        sender_type="user",
        msg_type="text",
        text="/ai do the thing",
        create_time_ms=1000,
        thread_id=thread_id,
    )


def _parsed(provider: AgentType = AgentType.CODEX) -> Any:
    parsed = parse_ai_command(
        "/ai do the thing",
        default_provider=provider,
        default_model="gpt-5.4",
        default_reasoning_effort="high",
    )
    assert parsed is not None
    return parsed


class _FakeWorkspaceManager:
    """Minimal workspace manager stand-in for resolver/session/dispatch seams."""

    def __init__(self, workspaces: list[SimpleNamespace] | None = None) -> None:
        self.workspaces: dict[str, SimpleNamespace] = {ws.id: ws for ws in (workspaces or [])}
        self.create_calls: list[dict[str, Any]] = []
        self.sessions: dict[str, SimpleNamespace] = {}
        self.provision_calls: list[dict[str, Any]] = []

    def get_workspace(self, workspace_id: str) -> SimpleNamespace | None:
        return self.workspaces.get(workspace_id)

    def list_workspaces(self) -> list[SimpleNamespace]:
        return list(self.workspaces.values())

    def create_workspace(self, payload: Any) -> SimpleNamespace:
        self.create_calls.append({"name": payload.name, "path": payload.path})
        ws = SimpleNamespace(id="ws-created", name=payload.name, path=payload.path)
        self.workspaces[ws.id] = ws
        return ws

    def add_session(self, session: SimpleNamespace) -> None:
        self.sessions[session.id] = session


def _make_service(
    tmp_path: Path,
    *,
    fake_manager: _FakeWorkspaceManager,
    managed_dispatcher: Any = None,
) -> FeishuAiCommandService:
    provided: list[SimpleNamespace] = []

    def resolver(cfg: FeishuAiCommandConfig, cwd: str) -> SimpleNamespace:
        # Mirror the production resolution algorithm through the fake manager.
        requested = cfg.workspace_id.strip()
        if requested:
            ws = fake_manager.get_workspace(requested)
            if ws is not None:
                return ws
        for ws in fake_manager.list_workspaces():
            if ws.name == DEFAULT_AI_COMMAND_WORKSPACE_NAME:
                return ws
        return fake_manager.create_workspace(
            SimpleNamespace(name=DEFAULT_AI_COMMAND_WORKSPACE_NAME, path=cwd)
        )

    async def provider(**kwargs: Any) -> SimpleNamespace:
        fake_manager.provision_calls.append(dict(kwargs))
        session = SimpleNamespace(
            id=f"sess-{len(fake_manager.provision_calls)}",
            tab_id=f"tab-{len(fake_manager.provision_calls)}",
            workspace_id=kwargs["workspace_id"],
            archived=False,
            env=dict(kwargs["env"]),
            agent_type=kwargs["agent_type"],
            cwd=kwargs.get("cwd"),
        )
        provided.append(session)
        fake_manager.add_session(session)
        return session

    async def default_dispatch(
        session: Any, prompt: str, turn_id: str, visible: str, metadata: Mapping[str, Any]
    ) -> str:
        return f"answer:{session.id}"

    # Provisioned managed tabs are treated as live, non-archived tabs so
    # channel reuse does not provision a second session. Report the session's
    # actual env so unchanged config does not trigger an env switch.
    def _get_tab(tab_id: str) -> SimpleNamespace | None:
        for sess in fake_manager.sessions.values():
            if sess.tab_id == tab_id:
                return SimpleNamespace(id=tab_id, archived=False, env=dict(sess.env))
        return None

    service = FeishuAiCommandService(
        state_path=tmp_path / "ai_ws.json",
        workspace_resolver=resolver,
        managed_session_provider=provider,
        managed_session_getter=fake_manager.sessions.get,
        tab_getter=_get_tab,
        tab_env_switcher=lambda *_a, **_kw: None,
        managed_turn_dispatcher=managed_dispatcher or default_dispatch,
    )
    service._fake_manager = fake_manager  # type: ignore[attr-defined]
    service._provided = provided  # type: ignore[attr-defined]
    return service


@pytest.mark.asyncio
async def test_default_resolution_creates_dedicated_workspace_on_demand(tmp_path: Path) -> None:
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})

    tab_id = await service._ensure_execution_tab(_message(), _parsed(), service.get_config())

    # A dedicated default workspace was created on demand and the tab is tracked.
    assert manager.create_calls == [
        {"name": DEFAULT_AI_COMMAND_WORKSPACE_NAME, "path": str(tmp_path)}
    ]
    assert tab_id == "tab-1"
    record = service._channel_record_for_tab(tab_id)
    assert record["workspace_id"] == "ws-created"
    assert record["session_id"] == "sess-1"
    # Provisioned as a managed Chat worker inside the workspace.
    provision = manager.provision_calls[0]
    assert provision["workspace_id"] == "ws-created"
    assert provision["agent_type"] == AgentType.CODEX
    assert provision["env"]["CODEX_MODEL"] == "gpt-5.4"
    # The validated /ai cwd is propagated so a pinned workspace cannot relocate
    # the session to the workspace root.
    assert provision["cwd"] == str(tmp_path)
    assert service._provided[0].cwd == str(tmp_path)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_default_resolution_reuses_existing_dedicated_workspace(tmp_path: Path) -> None:
    existing = SimpleNamespace(
        id="ws-feishu", name=DEFAULT_AI_COMMAND_WORKSPACE_NAME, path=str(tmp_path)
    )
    manager = _FakeWorkspaceManager(workspaces=[existing])
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})

    tab_id = await service._ensure_execution_tab(_message(), _parsed(), service.get_config())

    assert manager.create_calls == []  # reused, never created a second workspace
    assert service._channel_record_for_tab(tab_id)["workspace_id"] == "ws-feishu"


@pytest.mark.asyncio
async def test_explicit_workspace_id_is_used(tmp_path: Path) -> None:
    pinned = SimpleNamespace(id="ws-pinned", name="Custom Workspace", path=str(tmp_path))
    other = SimpleNamespace(
        id="ws-other", name=DEFAULT_AI_COMMAND_WORKSPACE_NAME, path=str(tmp_path)
    )
    manager = _FakeWorkspaceManager(workspaces=[pinned, other])
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "workspace_id": "ws-pinned", "cwd": str(tmp_path)})

    tab_id = await service._ensure_execution_tab(_message(), _parsed(), service.get_config())

    assert manager.create_calls == []
    assert service._channel_record_for_tab(tab_id)["workspace_id"] == "ws-pinned"


@pytest.mark.asyncio
async def test_missing_configured_workspace_falls_back_to_default(tmp_path: Path) -> None:
    dedicated = SimpleNamespace(
        id="ws-default", name=DEFAULT_AI_COMMAND_WORKSPACE_NAME, path=str(tmp_path)
    )
    manager = _FakeWorkspaceManager(workspaces=[dedicated])
    service = _make_service(tmp_path, fake_manager=manager)
    # Pinned id does not exist in the manager; resolver must not fail silently.
    service.update_config({"enabled": True, "workspace_id": "ws-gone", "cwd": str(tmp_path)})

    tab_id = await service._ensure_execution_tab(_message(), _parsed(), service.get_config())

    assert service._channel_record_for_tab(tab_id)["workspace_id"] == "ws-default"
    assert manager.create_calls == []


@pytest.mark.asyncio
async def test_channel_reuse_does_not_create_second_session(tmp_path: Path) -> None:
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg = service.get_config()
    message = _message()
    parsed = _parsed()

    first = await service._ensure_execution_tab(message, parsed, cfg)
    second = await service._ensure_execution_tab(message, parsed, cfg)

    assert first == second
    assert len(manager.provision_calls) == 1  # reused the mapped tab/session


@pytest.mark.asyncio
async def test_managed_dispatch_routes_through_managed_session(tmp_path: Path) -> None:
    manager = _FakeWorkspaceManager()
    dispatched: list[tuple[str, str, str]] = []

    async def managed_dispatch(
        session: Any, prompt: str, turn_id: str, visible: str, metadata: Mapping[str, Any]
    ) -> str:
        dispatched.append((session.id, turn_id, metadata["origin"]))
        return "managed answer"

    service = _make_service(tmp_path, fake_manager=manager, managed_dispatcher=managed_dispatch)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    tab_id = await service._ensure_execution_tab(_message(), _parsed(), service.get_config())

    answer = await service._dispatch_turn(
        tab_id,
        "prompt",
        "feishu-ai-om_ws_1",
        "do the thing",
        {"origin": "feishu_ai_command"},
    )

    assert answer == "managed answer"
    assert dispatched == [("sess-1", "feishu-ai-om_ws_1", "feishu_ai_command")]


@pytest.mark.asyncio
async def test_reuse_with_changed_env_uses_managed_env_switch(tmp_path: Path) -> None:
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg = service.get_config()
    message = _message()
    parsed = _parsed()

    tab_id = await service._ensure_execution_tab(message, parsed, cfg)
    assert len(manager.provision_calls) == 1

    switched: list[tuple[str, dict[str, str]]] = []

    async def fake_switch_managed_env(session_id: str, env: Mapping[str, str]) -> None:
        switched.append((session_id, dict(env)))

    service._switch_managed_env = fake_switch_managed_env  # type: ignore[method-assign, assignment]

    # A follow-up with a different reasoning effort reuses the same mapped tab
    # but hot-switches the managed session env instead of provisioning again.
    parsed_xhigh = parse_ai_command(
        "/ai do the thing",
        default_provider=AgentType.CODEX,
        default_model="gpt-5.4",
        default_reasoning_effort="xhigh",
    )
    assert parsed_xhigh is not None
    reused_tab_id = await service._ensure_execution_tab(message, parsed_xhigh, cfg)

    assert reused_tab_id == tab_id
    assert len(manager.provision_calls) == 1  # no second session
    assert switched and switched[0][0] == "sess-1"
    assert switched[0][1]["CODEX_REASONING_EFFORT"] == "xhigh"


def test_legacy_string_channel_record_still_resolves(tmp_path: Path) -> None:
    service = FeishuAiCommandService(state_path=tmp_path / "legacy.json")
    # A pre-existing plain-string channel_tabs entry (written by older builds)
    # must still be understood after the upgrade.
    service._store_channel_record("oc:main:codex", {"tab_id": "tab-legacy"})
    with service._lock:
        state = service._load_state()
        state["channel_tabs"]["oc:main:codex"] = "tab-legacy"
        service._save_state(state)

    assert service._channel_record_for_tab("tab-legacy") == {"tab_id": "tab-legacy"}
    assert service._channel_record_for_tab("missing") == {}


def test_legacy_tab_creator_seam_keeps_standalone_behavior(tmp_path: Path) -> None:
    created: list[dict[str, Any]] = []

    async def fake_create_tab(**kwargs: Any) -> str:
        created.append(kwargs)
        return "tab-standalone"

    # Injecting tab_creator (and no workspace seams) selects the legacy path.
    service = FeishuAiCommandService(
        state_path=tmp_path / "legacy_seam.json",
        tab_creator=fake_create_tab,
        tab_getter=lambda _tid: None,
    )
    assert service._uses_legacy_tabs() is True

    cfg = FeishuAiCommandConfig(cwd=str(tmp_path))
    record = service._normalize_channel_record(
        {"tab_id": "t", "session_id": "s", "workspace_id": "w"}
    )
    assert record == {"tab_id": "t", "session_id": "s", "workspace_id": "w"}

    # The legacy create helper builds the same standalone Chat tab kwargs.
    import asyncio

    tab_id = asyncio.run(
        service._create_legacy_tab(_message(), _parsed(), cfg, {"CODEX_MODEL": "gpt-5.4"})
    )
    assert tab_id == "tab-standalone"
    assert created[0]["session_kind"].value == "chat"
    assert created[0]["workspace_id"] if "workspace_id" in created[0] else True
    assert "workspace_id" not in created[0]  # legacy standalone tab stays ungrouped


def _workspace(workspace_id: str, name: str, path: str) -> Any:
    from datetime import datetime

    from claude_hub.models import Workspace

    now = datetime.now()
    return Workspace(
        id=workspace_id,
        name=name,
        path=path,
        default_branch="main",
        session_prefix=workspace_id.replace("-", "")[:12] or "feishuai",
        created_at=now,
        updated_at=now,
    )


def test_production_resolver_returns_pinned_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services.workspace_manager import workspace_manager

    pinned = _workspace("ws-pin", "Pinned", str(tmp_path))
    monkeypatch.setattr(workspace_manager, "workspaces", {pinned.id: pinned})
    service = FeishuAiCommandService(state_path=tmp_path / "prod.json")

    ws = service._resolve_workspace(FeishuAiCommandConfig(workspace_id="ws-pin"), str(tmp_path))
    assert ws.id == "ws-pin"


def test_production_resolver_creates_default_when_none_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services.workspace_manager import workspace_manager

    created: dict[str, Any] = {}

    def fake_create(payload: Any) -> Any:
        created["name"] = payload.name
        created["path"] = payload.path
        created["allow_duplicate"] = payload.allow_duplicate
        ws = _workspace("ws-new", payload.name, payload.path)
        workspace_manager.workspaces[ws.id] = ws
        return ws

    monkeypatch.setattr(workspace_manager, "workspaces", {})
    monkeypatch.setattr(workspace_manager, "create_workspace", fake_create)
    service = FeishuAiCommandService(state_path=tmp_path / "prod2.json")

    ws = service._resolve_workspace(FeishuAiCommandConfig(), str(tmp_path))

    assert ws.id == "ws-new"
    assert created["name"] == DEFAULT_AI_COMMAND_WORKSPACE_NAME
    assert created["path"] == str(tmp_path)
    # allow_duplicate bypasses the identity-collision guard so a cwd that already
    # hosts another workspace does not raise DuplicateWorkspaceError.
    assert created["allow_duplicate"] is True


def test_production_resolver_missing_pinned_id_falls_back_to_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services.workspace_manager import workspace_manager

    dedicated = _workspace("ws-default", DEFAULT_AI_COMMAND_WORKSPACE_NAME, str(tmp_path))
    monkeypatch.setattr(workspace_manager, "workspaces", {dedicated.id: dedicated})
    service = FeishuAiCommandService(state_path=tmp_path / "prod3.json")

    ws = service._resolve_workspace(
        FeishuAiCommandConfig(workspace_id="ws-does-not-exist"), str(tmp_path)
    )
    assert ws.id == "ws-default"


def test_safe_session_cwd_none_when_request_empty(tmp_path: Path) -> None:
    from claude_hub.services import feishu_ai_workspace as faw

    workspace = SimpleNamespace(id="ws", path=str(tmp_path))
    # Empty/whitespace cwd defers to workspace.path (None) rather than resolving
    # to Path.home(), which could be outside the workspace and crash provisioning.
    assert faw.safe_session_cwd(workspace, "") is None
    assert faw.safe_session_cwd(workspace, "   ") is None


def test_safe_session_cwd_forwarded_when_inside_workspace(tmp_path: Path) -> None:
    from claude_hub.services import feishu_ai_workspace as faw

    workspace = SimpleNamespace(id="ws", path=str(tmp_path))
    sub = tmp_path / "nested" / "job"
    sub.mkdir(parents=True)
    assert faw.safe_session_cwd(workspace, str(sub)) == str(sub)
    # Equal path is admissible.
    assert faw.safe_session_cwd(workspace, str(tmp_path)) == str(tmp_path)


def test_safe_session_cwd_falls_back_when_outside_workspace(tmp_path: Path) -> None:
    from claude_hub.services import feishu_ai_workspace as faw

    ws_root = tmp_path / "wsroot"
    ws_root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    workspace = SimpleNamespace(id="ws", path=str(ws_root))

    # An explicit but out-of-workspace cwd must not raise: it returns None so the
    # platform defaults to workspace.path.
    assert faw.safe_session_cwd(workspace, str(outside)) is None
    # A non-existent cwd is treated the same way.
    assert faw.safe_session_cwd(workspace, str(tmp_path / "missing")) is None


def test_production_resolver_reuses_dedicated_workspace_that_allows_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services.workspace_manager import workspace_manager

    dedicated = _workspace("ws-feishu", DEFAULT_AI_COMMAND_WORKSPACE_NAME, str(tmp_path))
    monkeypatch.setattr(workspace_manager, "workspaces", {dedicated.id: dedicated})

    def fail_create(payload: Any) -> Any:
        pytest.fail("must reuse the admissible dedicated workspace, not create one")

    monkeypatch.setattr(workspace_manager, "create_workspace", fail_create)
    service = FeishuAiCommandService(state_path=tmp_path / "reuse.json")

    # cwd equals the workspace path -> admissible -> reused.
    ws = service._resolve_workspace(FeishuAiCommandConfig(), str(tmp_path))
    assert ws.id == "ws-feishu"


def test_production_resolver_creates_when_dedicated_workspace_rejects_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services.workspace_manager import workspace_manager

    ws_root = tmp_path / "old-ws"
    ws_root.mkdir()
    new_cwd = tmp_path / "new-cwd"
    new_cwd.mkdir()
    # A pre-existing dedicated workspace rooted at a different (sibling) path.
    stale = _workspace("ws-old", DEFAULT_AI_COMMAND_WORKSPACE_NAME, str(ws_root))
    monkeypatch.setattr(workspace_manager, "workspaces", {stale.id: stale})

    created: dict[str, Any] = {}

    def fake_create(payload: Any) -> Any:
        created["path"] = payload.path
        created["allow_duplicate"] = payload.allow_duplicate
        ws = _workspace("ws-fresh", payload.name, payload.path)
        workspace_manager.workspaces[ws.id] = ws
        return ws

    monkeypatch.setattr(workspace_manager, "create_workspace", fake_create)
    service = FeishuAiCommandService(state_path=tmp_path / "fresh.json")

    # The new cwd is outside the old dedicated workspace, so the resolver must
    # not reuse it (provisioning would reject the cwd) and creates a fresh one.
    ws = service._resolve_workspace(FeishuAiCommandConfig(), str(new_cwd))
    assert ws.id == "ws-fresh"
    assert created["path"] == str(new_cwd)
    assert created["allow_duplicate"] is True


@pytest.mark.asyncio
async def test_empty_cfg_cwd_provisions_without_crash_and_defers_to_workspace(
    tmp_path: Path,
) -> None:
    """cfg.cwd='' must not resolve to Path.home() and crash against the workspace."""
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    # Leave cwd at its empty default; the fake workspace is rooted at tmp_path.
    service.update_config({"enabled": True, "cwd": ""})

    tab_id = await service._ensure_execution_tab(_message(), _parsed(), service.get_config())

    assert tab_id == "tab-1"
    # The session request carries None cwd (platform will use workspace.path),
    # never a Path.home() path that the workspace cannot host.
    assert manager.provision_calls[0]["cwd"] is None


@pytest.mark.asyncio
async def test_out_of_workspace_cwd_falls_back_instead_of_crashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit cwd outside the pinned workspace degrades to workspace.path."""
    from claude_hub.services import feishu_ai_workspace as faw

    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)

    ws_root = tmp_path / "pinned-root"
    ws_root.mkdir()
    outside = tmp_path / "outside-dir"
    outside.mkdir()

    # Pin a workspace rooted at ws_root; the harness resolver returns it.
    pinned = SimpleNamespace(id="ws-pinned", name="Pinned", path=str(ws_root))
    manager.workspaces[pinned.id] = pinned

    def resolver(cfg: FeishuAiCommandConfig, cwd: str) -> SimpleNamespace:
        return pinned

    service._workspace_resolver = resolver  # type: ignore[method-assign, assignment]
    service.update_config({"enabled": True, "workspace_id": "ws-pinned", "cwd": str(outside)})

    # Spy on the safe helper to prove the fallback is exercised without raising.
    called: dict[str, Any] = {}
    original = faw.safe_session_cwd

    def spy(workspace: Any, requested: str) -> str | None:
        result = original(workspace, requested)
        called["requested"] = requested
        called["result"] = result
        return result

    monkeypatch.setattr(faw, "safe_session_cwd", spy)

    tab_id = await service._ensure_execution_tab(_message(), _parsed(), service.get_config())

    assert tab_id == "tab-1"
    assert called["requested"] == str(outside)
    assert called["result"] is None  # rejected -> defer to workspace.path
    assert manager.provision_calls[0]["cwd"] is None


def test_workspace_id_config_persists_and_clears(tmp_path: Path) -> None:
    service = FeishuAiCommandService(state_path=tmp_path / "cfg.json")

    updated = service.update_config({"workspace_id": "ws-abc"})
    assert updated.workspace_id == "ws-abc"
    # Reloaded from disk through the same dataclass contract.
    assert service.get_config().workspace_id == "ws-abc"

    # An explicit empty string clears the pin (CLI --clear-workspace-id path).
    cleared = service.update_config({"workspace_id": ""})
    assert cleared.workspace_id == ""


def test_ai_command_patch_input_accepts_workspace_id() -> None:
    from claude_hub.api.routes.feishu_bot.ai_command import FeishuAiCommandPatchInput

    payload = FeishuAiCommandPatchInput(workspace_id="ws-xyz")
    assert payload.model_dump(exclude_none=True)["workspace_id"] == "ws-xyz"

    # Unknown fields remain forbidden so the surface stays explicit/validated.
    with pytest.raises(Exception):
        FeishuAiCommandPatchInput(not_a_real_field=1)  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_unsupported_managed_provider_falls_back_to_standalone_tab(
    tmp_path: Path,
) -> None:
    # TraeX supports direct Chat but not the MANAGED_CHAT surface, so /ai must
    # keep working via a standalone tab instead of failing workspace admission.
    from claude_hub.models import AgentType

    manager = _FakeWorkspaceManager()
    created_legacy: list[dict[str, Any]] = []

    async def fake_create_tab(**kwargs: Any) -> str:
        created_legacy.append(kwargs)
        return "tab-traex"

    service = FeishuAiCommandService(
        state_path=tmp_path / "traex.json",
        tab_creator=fake_create_tab,
        tab_getter=lambda _tid: None,
        workspace_resolver=lambda cfg, cwd: pytest.fail("resolver must not run for traex"),
        managed_session_provider=lambda **kw: pytest.fail("managed provider must not run"),
    )
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    parsed = parse_ai_command(
        "/ai do the thing",
        default_provider=AgentType.TRAEX,
        default_model="example-model-4df7bc7c84eb",
        default_reasoning_effort="high",
    )
    assert parsed is not None
    assert service._provider_supports_managed_chat(parsed.provider) is False

    tab_id = await service._ensure_execution_tab(_message(), parsed, service.get_config())

    assert tab_id == "tab-traex"
    assert created_legacy and "workspace_id" not in created_legacy[0]
    assert manager.provision_calls == []
    # The fallback record carries no managed session identity.
    assert service._channel_record_for_tab("tab-traex") == {"tab_id": "tab-traex"}


# ---------------------------------------------------------------------------
# Review-fix round 2: session isolation, duplicate identity, stale sessions,
# and safe-retry cancellation.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_distinct_channels_provision_distinct_sessions(tmp_path: Path) -> None:
    """reuse_existing=False: two Feishu channels never share one WORKER session."""
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg = service.get_config()
    parsed = _parsed()

    first_msg = _message(message_id="om_a", thread_id="thread-a")
    second_msg = _message(message_id="om_b", thread_id="thread-b")
    first_tab = await service._ensure_execution_tab(first_msg, parsed, cfg)
    second_tab = await service._ensure_execution_tab(second_msg, parsed, cfg)

    assert first_tab != second_tab
    assert len(manager.provision_calls) == 2  # no advisory reuse across channels
    # Every provisioning request forbids best-effort reuse.
    assert all(call["cwd"] == str(tmp_path) for call in manager.provision_calls)


@pytest.mark.asyncio
async def test_maso_model_switch_reuses_pinned_endpoint(tmp_path: Path) -> None:
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg, message = service.get_config(), _message()
    first = parse_ai_command(
        "/ai test",
        default_provider=AgentType.MASO,
        default_model="example-backend_reasoning_high",
        default_reasoning_effort="high",
    )
    second = parse_ai_command(
        "/ai test",
        default_provider=AgentType.MASO,
        default_model="deepseek-example-reasoning-high",
        default_reasoning_effort="high",
    )
    assert first is not None and second is not None
    tab_id = await service._ensure_execution_tab(message, first, cfg)
    manager.sessions["sess-1"].env["MASO_BASE_URL"] = "http://127.0.0.1:11004"
    switched: list[dict[str, str]] = []

    async def switch(_session_id: str, env: Mapping[str, str]) -> None:
        switched.append(dict(env))

    service._switch_managed_env = switch  # type: ignore[method-assign, assignment]
    assert await service._ensure_execution_tab(message, second, cfg) == tab_id
    assert switched[0]["MASO_BASE_URL"] == "http://127.0.0.1:11004"
    assert switched[0]["MASO_MODEL"] == "deepseek-example-reasoning-high"


@pytest.mark.asyncio
async def test_maso_legacy_endpoint_mismatch_provisions_fresh_session(tmp_path: Path) -> None:
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    message, cfg = _message(), service.get_config()
    parsed = parse_ai_command(
        "/ai test",
        default_provider=AgentType.MASO,
        default_model="example-backend_reasoning_high",
        default_reasoning_effort="high",
    )
    assert parsed is not None
    first = await service._ensure_execution_tab(message, parsed, cfg)
    manager.sessions["sess-1"].env["MASO_BASE_URL"] = "http://127.0.0.1:9796"
    service._tab_getter = lambda tab_id: SimpleNamespace(  # type: ignore[assignment]
        id=tab_id, archived=False, env={"MASO_BASE_URL": "http://127.0.0.1:11004"}
    )
    second = await service._ensure_execution_tab(message, parsed, cfg)
    assert second != first
    assert len(manager.provision_calls) == 2


@pytest.mark.asyncio
async def test_stale_managed_session_triggers_fresh_provisioning(tmp_path: Path) -> None:
    """A mapped record whose managed session is gone is not reused."""
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg = service.get_config()
    message = _message()
    parsed = _parsed()

    first_tab = await service._ensure_execution_tab(message, parsed, cfg)
    assert len(manager.provision_calls) == 1
    record = service._channel_record_for_tab(first_tab)
    session_id = record["session_id"]

    # Simulate the managed WORKER session being deleted/archived while its tab
    # record (and the channel map entry) still lingers.
    manager.sessions.pop(session_id, None)

    second_tab = await service._ensure_execution_tab(message, parsed, cfg)

    # A fresh managed session is provisioned and the channel map repointed to it.
    assert len(manager.provision_calls) == 2
    new_record = service._channel_record_for_tab(second_tab)
    assert new_record["session_id"] != session_id
    assert manager.sessions[new_record["session_id"]] is not None


@pytest.mark.asyncio
async def test_archived_managed_session_triggers_fresh_provisioning(tmp_path: Path) -> None:
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg = service.get_config()
    message = _message()
    parsed = _parsed()

    first_tab = await service._ensure_execution_tab(message, parsed, cfg)
    record = service._channel_record_for_tab(first_tab)
    manager.sessions[record["session_id"]].archived = True

    # The tab itself still resolves as a live, non-archived tab; only the
    # backing managed session is dead. This isolates the new session-liveness
    # guard from the pre-existing tab liveness check.
    assert service._get_tab(first_tab) is not None
    assert service._get_managed_session(record["session_id"]) is None

    second_tab = await service._ensure_execution_tab(message, parsed, cfg)

    assert len(manager.provision_calls) == 2
    assert service._channel_record_for_tab(second_tab)["session_id"] != record["session_id"]


class _FakeTailerManager:
    """Minimal managed Chat tailer for exercising cancellation/retirement."""

    def __init__(self, retirement: Any) -> None:
        self._retirement = retirement
        self.retired: list[tuple[str, str | None]] = []
        self.unsubscribed: list[str] = []

    async def subscribe_completion(self, session: Any) -> asyncio.Queue[Any]:
        return asyncio.Queue()  # never emits; the awaiting task gets cancelled

    async def send_message(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def retire_external_turn(self, session: Any, expected_turn_id: str | None = None) -> Any:
        self.retired.append((session.id, expected_turn_id))
        return self._retirement

    def unsubscribe_completion(self, session_id: str, queue: Any) -> None:
        self.unsubscribed.append(session_id)


async def _run_dispatch_until_cancelled(
    monkeypatch: pytest.MonkeyPatch, retirement: Any
) -> tuple[Any, _FakeTailerManager]:
    from claude_hub.api import agent_stream as agent_stream_module
    from claude_hub.services import feishu_ai_workspace as faw

    fake_tailer = _FakeTailerManager(retirement)
    monkeypatch.setattr(agent_stream_module, "get_managed_tailer_manager", lambda: fake_tailer)
    session = SimpleNamespace(id="sess-cancel", tab_id="tab-cancel", archived=False)
    task = asyncio.ensure_future(
        faw.dispatch_managed_turn(
            session,
            "prompt",
            "turn-1",
            "visible",
            {"origin": "feishu_ai_command"},
        )
    )
    # Let the task subscribe and park on queue.get(), then cancel it.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    task.cancel()
    return task, fake_tailer


@pytest.mark.asyncio
async def test_safe_retry_cancellation_raises_external_dispatch_retired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.api.routes.agent_stream.dispatch import ExternalDispatchRetired
    from claude_hub.services.agent_stream.runtime.values import ExternalTurnRetirement

    task, fake_tailer = await _run_dispatch_until_cancelled(
        monkeypatch, ExternalTurnRetirement.CANCELLED_MATCHING
    )
    with pytest.raises(ExternalDispatchRetired):
        await task
    assert fake_tailer.retired == [("sess-cancel", "turn-1")]
    assert fake_tailer.unsubscribed == ["sess-cancel"]


@pytest.mark.asyncio
async def test_not_started_cancellation_also_raises_retired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.api.routes.agent_stream.dispatch import ExternalDispatchRetired
    from claude_hub.services.agent_stream.runtime.values import ExternalTurnRetirement

    task, _fake_tailer = await _run_dispatch_until_cancelled(
        monkeypatch, ExternalTurnRetirement.NOT_STARTED
    )
    with pytest.raises(ExternalDispatchRetired):
        await task


@pytest.mark.asyncio
async def test_unsafe_retry_cancellation_preserves_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-retryable retirement re-raises plain CancelledError (claim retained)."""
    from claude_hub.api.routes.agent_stream.dispatch import ExternalDispatchRetired
    from claude_hub.services.agent_stream.runtime.values import ExternalTurnRetirement

    task, _fake_tailer = await _run_dispatch_until_cancelled(
        monkeypatch, ExternalTurnRetirement.ALREADY_TERMINAL
    )
    # CancelledError is re-raised, but it must NOT be promoted to the
    # retry-safe subclass (that would wrongly release the delivery claim).
    with pytest.raises(asyncio.CancelledError) as exc_info:
        await task
    assert not isinstance(exc_info.value, ExternalDispatchRetired)
    assert task.done()


@pytest.mark.asyncio
async def test_production_provisioning_creates_tab_with_workspace_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: real ensure_workspace_agent -> ttyd_manager.create_tab stamps
    workspace_id/workspace_role/managed_session_id on the runtime tab."""
    from datetime import datetime

    from claude_hub.models import (
        SessionKind,
        TerminalTab,
        WorkspaceSessionRole,
    )
    from claude_hub.services import feishu_ai_workspace as faw
    from claude_hub.services import ttyd_manager
    from claude_hub.services.workspace_manager import workspace_manager

    workspace_manager.workspaces.clear()
    workspace_manager.sessions.clear()
    monkeypatch.setattr(workspace_manager, "_save_state", lambda: None)
    monkeypatch.setattr(workspace_manager, "_save_workspace_state", lambda _id: None)

    captured: dict[str, Any] = {}

    async def fake_create_tab(**kwargs: Any) -> TerminalTab:
        captured.update(kwargs)
        return TerminalTab(
            id="tab-runtime-1",
            name=kwargs["name"],
            cwd=kwargs.get("cwd"),
            solo_mode=kwargs.get("solo_mode", True),
            agent_type=kwargs["agent_type"],
            session_kind=kwargs["session_kind"],
            target=kwargs["target"],
            port=19001,
            created_at=datetime.now(),
            is_active=True,
            workspace_id=kwargs.get("workspace_id"),
            workspace_name=kwargs.get("workspace_name"),
            workspace_role=kwargs.get("workspace_role"),
            managed_session_id=kwargs.get("managed_session_id"),
        )

    monkeypatch.setattr(ttyd_manager, "create_tab", fake_create_tab)

    # Wrap (not replace) the real platform method so we can assert the exact
    # EnsureWorkspaceAgentRequest the /ai path sends while still exercising the
    # full provisioning -> create_tab -> ManagedSession flow.
    real_ensure = workspace_manager.ensure_workspace_agent
    request_seen: dict[str, Any] = {}

    async def spy_ensure(workspace_id: str, payload: Any, *, bootstrap: bool = True) -> Any:
        request_seen["payload"] = payload
        request_seen["bootstrap"] = bootstrap
        return await real_ensure(workspace_id, payload, bootstrap=bootstrap)

    monkeypatch.setattr(workspace_manager, "ensure_workspace_agent", spy_ensure)

    workspace = workspace_manager.create_workspace(
        _workspace_create_payload(tmp_path, "ws-runtime", "Feishu /ai Runtime")
    )
    try:
        session = await faw.provide_managed_session(
            workspace_id=workspace.id,
            agent_type=AgentType.CODEX,
            env={"CODEX_MODEL": "gpt-5.4"},
            title="Feishu /ai · abc123",
            cwd=str(tmp_path),
        )

        # The production request forbids advisory reuse and runs without a
        # bootstrap prompt, and carries the validated /ai cwd.
        request = request_seen["payload"]
        assert request.reuse_existing is False
        assert request_seen["bootstrap"] is False
        assert request.cwd == str(tmp_path)
        assert request.session_kind == SessionKind.CHAT
        assert request.role == WorkspaceSessionRole.ORCHESTRATOR

        # The provisioning request disabled advisory reuse.
        assert session.workspace_id == workspace.id
        assert session.role == WorkspaceSessionRole.ORCHESTRATOR
        assert session.session_kind == SessionKind.CHAT

        # The runtime tab created through the real provisioning path carries the
        # workspace attribution that makes it render under the workspace.
        assert captured["workspace_id"] == workspace.id
        assert captured["workspace_name"] == workspace.name
        assert captured["workspace_role"] == WorkspaceSessionRole.ORCHESTRATOR
        assert captured["managed_session_id"] == session.id
        assert captured["session_kind"] == SessionKind.CHAT
        assert captured["cwd"] == str(tmp_path)
        # The managed session points back at the tab the stub created, so the
        # service can later look up the tab by id and dispatch through it.
        assert session.tab_id == "tab-runtime-1"
    finally:
        workspace_manager.workspaces.clear()
        workspace_manager.sessions.clear()


def _workspace_create_payload(tmp_path: Path, workspace_id: str, name: str) -> Any:
    from claude_hub.models import WorkspaceCreate

    return WorkspaceCreate(
        name=name,
        path=str(tmp_path),
        session_prefix=workspace_id.replace("-", "")[:12] or "feishuai",
    )


@pytest.mark.asyncio
async def test_web_session_and_agent_workspace_integrated_ai_command(tmp_path: Path) -> None:
    """Combined regression: web_session user-identity transport + Agent Workspace managed Chat."""
    import base64
    import time

    import httpx

    from claude_hub.services.feishu_bot import FeishuMessageDedupStore
    from claude_hub.services.feishu_user_client import FeishuUserClient
    from claude_hub.services.feishu_user_token_store import FeishuUserTokenStore
    from claude_hub.services.feishu_web_session import (
        REACT_DONE,
        REACT_ON_IT,
        TYPE_POST,
        FeishuWebSession,
        FeishuWebSessionStore,
        decode,
        encode,
    )

    token_store = FeishuUserTokenStore(
        path=tmp_path / "feishu_user_tokens.json",
        key_path=tmp_path / "feishu_user_tokens.key",
    )
    web_store = FeishuWebSessionStore(
        path=tmp_path / "feishu_web_session.json",
        key_path=tmp_path / "feishu_web_session.key",
    )
    web_store.save(
        FeishuWebSession(
            region="feishu",
            cookies={"session": "sess_integrated_token_123456"},
            csrf_token="csrf_integrated_123456",
            user_id="7111222333444555666",
            open_id="ou_owner",
            name="Dot Owner",
            saved_at=time.time(),
        )
    )

    reactions_added: list[tuple[str, str]] = []
    sent_messages: list[dict[str, Any]] = []

    def gateway_handler(request: httpx.Request) -> httpx.Response:
        pkt = decode("Packet", request.content)
        cmd_id = int(pkt.get("cmd", 0))
        inner_raw = base64.b64decode(pkt.get("payload", ""))
        if cmd_id == 43:  # PullMessagesByPositionsRequest
            resp_bytes = encode("lark_messages_PullMessagesByPositionsResponse", {"messages": {}})
        elif cmd_id == 8:  # PullMessagesByIdsRequest
            resp_bytes = encode("lark_messages_PullMessagesByIdsResponse", {"messages": {}})
        elif cmd_id == 64:  # PullChatsByIdsRequest
            req_dec = decode("lark_chats_PullChatsByIdsRequest", inner_raw)
            resp_bytes = encode(
                "lark_chats_PullChatsByIdsResponse",
                {"chats": {cid: {"id": cid, "chatMode": 1} for cid in req_dec["chatIds"]}},
            )
        elif cmd_id == 25:  # PutReactionRequest
            req_dec = decode("reactions_PutReactionRequest", inner_raw)
            reactions_added.append((req_dec["messageId"], req_dec["reactionType"]))
            resp_bytes = encode("reactions_PutReactionResponse", {"count": 1})
        elif cmd_id == 26:  # DeleteReactionRequest
            resp_bytes = encode("reactions_DeleteReactionResponse", {})
        elif cmd_id == 5:  # PutMessageRequest
            req_dec = decode("lark_messages_PutMessageRequest", inner_raw)
            sent_messages.append(req_dec)
            resp_bytes = encode(
                "lark_messages_PutMessageResponse",
                {
                    "message": {
                        "id": f"740000000000000990{len(sent_messages)}",
                        "type": req_dec.get("type", TYPE_POST),
                        "fromId": "7111222333444555666",
                        "createTime": int(time.time()),
                        "chatId": req_dec.get("chatId", "7300000000000000101"),
                        "parentId": req_dec.get("parentId", ""),
                        "rootId": req_dec.get("rootId", ""),
                        "position": 10 + len(sent_messages),
                    }
                },
            )
        else:
            raise AssertionError(f"Unexpected gateway cmd {cmd_id}")
        out_pkt = encode(
            "Packet",
            {
                "payloadType": 1,
                "cmd": cmd_id,
                "status": 0,
                "cid": pkt.get("cid") or "cid-int",
                "payload": base64.b64encode(resp_bytes).decode("ascii"),
            },
        )
        return httpx.Response(200, content=out_pkt)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(gateway_handler))
    fake_manager = _FakeWorkspaceManager(
        workspaces=[
            SimpleNamespace(id="ws-pinned-integrated", name="Feishu /ai", path=str(tmp_path))
        ]
    )
    managed_dispatches: list[tuple[str, str, str]] = []

    async def dispatch_managed(
        session: Any,
        prompt: str,
        turn_id: str,
        visible_text: str,
        metadata: Mapping[str, Any],
    ) -> str:
        managed_dispatches.append((session.id, session.workspace_id, turn_id))
        return "Agent Workspace 与 Web Session 联合验证通过。"

    try:
        service = _make_service(
            tmp_path,
            fake_manager=fake_manager,
            managed_dispatcher=dispatch_managed,
        )
        service._token_store = token_store
        service._web_session_store = web_store
        service._dedup = FeishuMessageDedupStore(tmp_path / "dedup_integrated.json")
        service._user_client_factory = lambda cfg: FeishuUserClient(
            token_store,
            open_id=cfg.owner_open_id or None,
            app_id=cfg.app_id or None,
            client=mock_http,
            web_session_store=web_store,
            send_mode=cfg.send_mode,
        )
        service.update_config(
            {
                "enabled": True,
                "owner_open_id": "ou_owner",
                "workspace_id": "ws-pinned-integrated",
                "send_mode": "web_session",
                "cwd": str(tmp_path),
            }
        )

        msg = FeishuUserMessage(
            message_id="7400000000000000888",
            chat_id="7300000000000000101",
            sender_open_id="7111222333444555666",
            sender_type="user",
            msg_type="text",
            text="/ai 检查联合工作流",
            create_time_ms=1710000005000,
        )
        result = await service.handle_message(msg)
        assert result.handled is True
        assert result.status == "completed"
        assert result.tab_id == "tab-1"
        assert managed_dispatches == [
            ("sess-1", "ws-pinned-integrated", "feishu-ai-7400000000000000888")
        ]
        assert reactions_added == [
            ("7400000000000000888", REACT_ON_IT),
            ("7400000000000000888", REACT_DONE),
        ]
        assert len(sent_messages) == 1
        final_text = sent_messages[0]["content"]["richText"]["innerText"]
        assert "Agent Workspace 与 Web Session 联合验证通过。" in final_text
        assert "🤖 AI 代答，仅供参考" in final_text
    finally:
        await mock_http.aclose()


@pytest.mark.asyncio
async def test_maso_live_transport_mismatch_replaces_even_without_model_change(
    tmp_path, monkeypatch
):
    from claude_hub.services import feishu_ai_workspace

    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg, message = service.get_config(), _message()
    parsed = parse_ai_command(
        "/ai test",
        default_provider=AgentType.MASO,
        default_model="example-backend_reasoning_high",
        default_reasoning_effort="high",
    )
    assert parsed is not None
    first = await service._ensure_execution_tab(message, parsed, cfg)
    manager.sessions["sess-1"].env["MASO_BASE_URL"] = "http://127.0.0.1:11004"
    monkeypatch.setattr(
        feishu_ai_workspace, "live_maso_endpoint", lambda *_: "http://127.0.0.1:9796"
    )
    second = await service._ensure_execution_tab(message, parsed, cfg)
    assert second != first
    assert len(manager.provision_calls) == 2


@pytest.mark.asyncio
async def test_maso_switch_endpoint_error_provisions_new_session(tmp_path, monkeypatch):
    from claude_hub.services import feishu_ai_workspace

    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg, message = service.get_config(), _message()
    first = parse_ai_command(
        "/ai test",
        default_provider=AgentType.MASO,
        default_model="example-backend_reasoning_high",
        default_reasoning_effort="high",
    )
    second = parse_ai_command(
        "/ai test",
        default_provider=AgentType.MASO,
        default_model="deepseek-example-reasoning-high",
        default_reasoning_effort="high",
    )
    assert first is not None and second is not None
    first_tab = await service._ensure_execution_tab(message, first, cfg)
    monkeypatch.setattr(feishu_ai_workspace, "live_maso_endpoint", lambda *_: None)

    async def fail_switch(*_args):
        raise ValueError("Create a new MASO Chat to change MASO_BASE_URL")

    service._switch_managed_env = fail_switch
    assert await service._ensure_execution_tab(message, second, cfg) != first_tab
    assert len(manager.provision_calls) == 2


@pytest.mark.asyncio
async def test_managed_switch_rolls_back_tab_and_session_on_tailer_failure(monkeypatch):
    from claude_hub.api import agent_stream
    from claude_hub.services import feishu_ai_workspace, ttyd_manager
    from claude_hub.services.workspace_manager import workspace_manager

    old = {"MASO_BASE_URL": "http://127.0.0.1:11004", "MASO_MODEL": "old"}
    new = {"MASO_BASE_URL": "http://127.0.0.1:11004", "MASO_MODEL": "new"}
    session = SimpleNamespace(tab_id="tab", solo_mode=True, env=dict(old))
    tab = SimpleNamespace(id="tab", solo_mode=True, env=dict(old))
    state = {"env": dict(old)}
    monkeypatch.setattr(workspace_manager, "sessions", {"session": session})
    monkeypatch.setattr(ttyd_manager, "get_tab", lambda _id: tab)

    async def switch(_id, env, solo_mode=None):
        state["env"] = dict(env)
        return SimpleNamespace(id="tab", solo_mode=solo_mode, env=dict(env))

    def update(_id, *, tab_id, env, solo_mode):
        updated = SimpleNamespace(tab_id=tab_id, env=dict(env), solo_mode=solo_mode)
        workspace_manager.sessions["session"] = updated
        return updated

    def fail(_session, _env):
        raise ValueError("Create a new MASO Chat to change MASO_BASE_URL")

    monkeypatch.setattr(ttyd_manager, "switch_env", switch)
    monkeypatch.setattr(workspace_manager, "update_managed_chat_configuration", update)
    monkeypatch.setattr(
        agent_stream, "get_managed_tailer_manager", lambda: SimpleNamespace(set_env=fail)
    )
    with pytest.raises(ValueError, match="MASO_BASE_URL"):
        await feishu_ai_workspace.switch_managed_env("session", new)
    assert state["env"] == old
    assert workspace_manager.sessions["session"].env == old


@pytest.mark.asyncio
async def test_legacy_maso_switch_rolls_back_on_tailer_failure(monkeypatch):
    from claude_hub.api import agent_stream
    from claude_hub.services import feishu_ai_workspace, ttyd_manager

    old = {"MASO_BASE_URL": "http://127.0.0.1:11004", "MASO_MODEL": "old"}
    new = {"MASO_BASE_URL": "http://127.0.0.1:11004", "MASO_MODEL": "new"}
    tab = SimpleNamespace(id="tab", solo_mode=True, agent_type=AgentType.MASO, env=dict(old))
    state = {"env": dict(old)}
    monkeypatch.setattr(ttyd_manager, "get_tab", lambda _id: tab)

    async def switch(_id, env, solo_mode=None):
        state["env"] = dict(env)
        return SimpleNamespace(env=dict(env))

    def fail(_session, _env):
        raise ValueError("Create a new MASO Chat to change MASO_BASE_URL")

    monkeypatch.setattr(ttyd_manager, "switch_env", switch)
    monkeypatch.setattr(agent_stream, "_terminal_tab_stream_session", lambda _id: object())
    monkeypatch.setattr(
        agent_stream, "_get_tab_tailer_manager", lambda: SimpleNamespace(set_env=fail)
    )
    with pytest.raises(ValueError, match="MASO_BASE_URL"):
        await feishu_ai_workspace.switch_tab_env(
            SimpleNamespace(_tab_env_switcher=None), "tab", new
        )
    assert state["env"] == old


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.parametrize(
    ("reply_in_thread", "send_interim", "interims", "finals", "incoming", "expected"),
    [
        (True, True, ["omt_first"] * 2, ["omt_first"] * 2, [None, "omt_first"], 1),
        (
            True,
            True,
            ["omt_first", "omt_second"],
            ["omt_first", "omt_second"],
            [None, None],
            2,
        ),
        (False, True, ["omt_ignored"] * 2, ["omt_ignored"] * 2, [None, None], 1),
        (True, False, [None, None], [None, None], [None, None], 2),
        (True, True, [None, "omt_final"], ["omt_final"] * 2, [None, "omt_final"], 1),
        (True, False, [None, None], ["omt_first", "omt_second"], [None, None], 2),
        (True, False, [None, None], ["omt_final"] * 2, [None, "omt_final"], 1),
        (False, False, [None, None], [None, None], [None, None], 1),
    ],
)
async def test_reply_created_thread_session_identity(
    tmp_path: Path,
    reply_in_thread,
    send_interim,
    interims,
    finals,
    incoming,
    expected,
    concurrent,
) -> None:
    from claude_hub.services.feishu_bot import (
        FeishuMessageDedupStore,
        FeishuReplyReceipt,
    )

    manager = _FakeWorkspaceManager()
    dispatches = []
    final_started, second_ack, release_final = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    second_dispatched = asyncio.Event()
    replies = []

    async def dispatch(session, prompt, turn_id, visible, metadata):
        thread = metadata["thread_id"]
        if thread or not reply_in_thread:
            assert service._channel_locks[f"oc_ws_chat:{thread or 'main'}"].locked()
        if metadata["message_id"] == "om_ws_1":
            second_dispatched.set()
        dispatches.append((session.id, session.tab_id, thread))
        return "answer"

    service = _make_service(tmp_path, fake_manager=manager, managed_dispatcher=dispatch)
    service._dedup = FeishuMessageDedupStore(tmp_path / "dedup.json")

    class Client:
        def resolve_record(self):
            return SimpleNamespace(open_id="ou_owner")

        def require_send_as_user_scope(self, **kwargs):
            pass

        async def list_messages(self, **kwargs):
            return []

        async def add_reaction_as_user(self, message_id, emoji):
            if message_id == "om_ws_1":
                second_ack.set()
            return "reaction"

        async def delete_reaction_as_user(self, *args):
            pass

        async def reply_as_user(self, message_id, *args, **kwargs):
            index = int(message_id.rsplit("_", 1)[-1])
            is_final = "final" in kwargs["uuid"]
            if concurrent and is_final and index == 0:
                final_started.set()
                await release_final.wait()
            replies.append((index, is_final))
            threads = finals if is_final else interims
            return FeishuReplyReceipt(
                message_id=f"reply-{kwargs['uuid']}", thread_id=threads[index]
            )

    client: Any = Client()
    service._user_client_factory = lambda cfg: client
    service.update_config(
        {
            "enabled": True,
            "owner_open_id": "ou_owner",
            "provider": "codex",
            "model": "gpt-5.4",
            "cwd": str(tmp_path),
            "reply_in_thread": reply_in_thread,
            "send_interim_reply": send_interim,
        }
    )
    if concurrent:
        async with asyncio.timeout(5):
            first = asyncio.create_task(service.handle_message(_message("om_ws_0", incoming[0])))
            await final_started.wait()
            second = asyncio.create_task(service.handle_message(_message("om_ws_1", incoming[1])))
            await second_ack.wait()
            if reply_in_thread and not any(incoming) and not any(interims):
                await second_dispatched.wait()
                assert {
                    "oc_ws_chat:main:codex:pending:om_ws_0",
                    "oc_ws_chat:main:codex:pending:om_ws_1",
                } <= service._load_state()["channel_tabs"].keys()
            elif not reply_in_thread or incoming[1] == finals[0] or interims[1] == finals[0]:
                assert not second_dispatched.is_set()
            release_final.set()
            results = list(await asyncio.gather(first, second))
    else:
        results = [
            await service.handle_message(_message(f"om_ws_{index}", thread))
            for index, thread in enumerate(incoming)
        ]
    assert [result.status for result in results] == ["completed", "completed"]
    assert sorted(replies) == [
        (i, final) for i in range(2) for final in ([False, True] if send_interim else [True])
    ]
    assert len(manager.provision_calls) == expected
    assert len({entry[0] for entry in dispatches}) == expected
    assert len({result.tab_id for result in results}) == expected
    channels = service._load_state()["channel_tabs"]
    effective = [
        thread or ((interim or final) if reply_in_thread else None)
        for thread, interim, final in zip(incoming, interims, finals)
    ]
    assert [result.thread_id for result in results] == effective
    for index, thread in enumerate(effective):
        key = f"oc_ws_chat:{thread or 'main'}:codex"
        if reply_in_thread and not thread:
            key += f":pending:om_ws_{index}"
        record = channels[key]
        assert (record["session_id"], record["tab_id"]) == dispatches[index][:2]
    if all(effective):
        assert "oc_ws_chat:main:codex" not in channels
    for index, provision in enumerate(manager.provision_calls):
        initial_thread = incoming[index] or (interims[index] if reply_in_thread else None)
        assert provision["title"].endswith((initial_thread or "oc_ws_chat")[-6:])
    assert [entry[2] for entry in dispatches] == [
        thread or (interim if reply_in_thread else None)
        for thread, interim in zip(incoming, interims)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("crash_during_dispatch", [False, True])
async def test_final_only_thread_recovery_keeps_session_private(
    tmp_path: Path, crash_during_dispatch: bool
) -> None:
    from dataclasses import replace
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    from claude_hub.models import AgentStreamEvent, AgentStreamEventType
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.feishu_ai_poller import FeishuAiPoller
    from claude_hub.services.feishu_bot import (
        FeishuMessageDedupStore,
        FeishuReplyReceipt,
    )

    manager = _FakeWorkspaceManager()
    dispatched = []
    durable_answer = asyncio.Event()

    async def dispatch(session, prompt, turn_id, visible, metadata):
        dispatched.append(session.id)
        if crash_during_dispatch and metadata["message_id"] == "om_ws_0":
            await AgentStreamStore(session.workspace_id, session.id).append(
                AgentStreamEvent(
                    stream_sequence=0,
                    session_id=session.id,
                    tab_id=session.tab_id,
                    agent_type=AgentType.CODEX,
                    type=AgentStreamEventType.TURN_COMPLETED,
                    turn_id=turn_id,
                    created_at=datetime.now(timezone.utc),
                    payload={"status": "completed", "final_text": "answer"},
                )
            )
            durable_answer.set()
            await asyncio.Event().wait()
        return "answer"

    service = _make_service(tmp_path, fake_manager=manager, managed_dispatcher=dispatch)
    service._dedup = FeishuMessageDedupStore(tmp_path / "dedup.json")
    final_started = asyncio.Event()
    replay_started, release_replay = asyncio.Event(), asyncio.Event()
    recovering = False

    async def reply(message_id, *args, **kwargs):
        thread = None
        if "final" in kwargs["uuid"]:
            if message_id == "om_ws_0":
                if recovering:
                    replay_started.set()
                    await release_replay.wait()
                else:
                    final_started.set()
                    await asyncio.Event().wait()
            thread = "omt_first" if message_id == "om_ws_0" else "omt_second"
        return FeishuReplyReceipt(message_id=f"reply-{kwargs['uuid']}", thread_id=thread)

    async def add_reaction(message_id, emoji):
        assert emoji in {"OnIt", "DONE"}
        return f"reaction-{message_id}"

    client: Any = SimpleNamespace(
        resolve_record=lambda: SimpleNamespace(open_id="ou_owner"),
        require_send_as_user_scope=lambda **kwargs: None,
        list_messages=AsyncMock(return_value=[]),
        add_reaction_as_user=AsyncMock(side_effect=add_reaction),
        delete_reaction_as_user=AsyncMock(),
        reply_as_user=reply,
    )
    service._user_client_factory = lambda cfg: client
    service.update_config(
        {
            "enabled": True,
            "owner_open_id": "ou_owner",
            "provider": "codex",
            "model": "gpt-5.4",
            "cwd": str(tmp_path),
            "reply_in_thread": True,
        }
    )
    first_message = replace(_message("om_ws_0"), text="/ai --effort xhigh inspect")
    service.enqueue_pending_command(first_message)
    first = asyncio.create_task(service.handle_message(first_message))
    async with asyncio.timeout(5):
        await (durable_answer if crash_during_dispatch else final_started).wait()
    pending = service.get_pending_command("om_ws_0")
    assert pending is not None and pending["state"] == "in_flight"
    assert pending["dispatch_state"] == (
        "dispatched" if crash_during_dispatch else "turn_completed"
    )
    assert not pending["interim_message_id"]
    assert pending["ack_reaction_id"] == "reaction-om_ws_0"
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    # Restore the pre-cancellation row to simulate a process exit with no cleanup.
    service.mark_pending_command_state(
        "om_ws_0",
        "in_flight",
        dispatch_state=pending["dispatch_state"],
        ack_reaction_id=pending["ack_reaction_id"],
    )
    client.delete_reaction_as_user.reset_mock()
    service = _make_service(tmp_path, fake_manager=manager, managed_dispatcher=dispatch)
    service._dedup = FeishuMessageDedupStore(tmp_path / "dedup.json")
    service._user_client_factory = lambda cfg: client
    assert "oc_ws_chat:main:codex" not in service._load_state()["channel_tabs"]
    second = await service.handle_message(_message("om_ws_1"))
    assert second.status == "completed" and second.tab_id == "tab-2"
    # Feishu may already expose the topic before the restarted poller replays
    # the first reply. Change defaults to verify recovery uses the original
    # session's provider and reply mode.
    service.update_config({"provider": "claude", "reply_in_thread": False})
    followup = replace(
        _message("om_ws_2", "omt_first"),
        text="/ai --provider codex --model gpt-5.4 --effort xhigh follow up",
    )
    service.enqueue_pending_command(followup)
    recovering = True
    poller = FeishuAiPoller(service)
    workers, ids = poller._schedule_durable_pending_queue()
    assert ids == ["om_ws_0", "om_ws_2"]
    async with asyncio.timeout(5):
        await replay_started.wait()
        assert dispatched == ["sess-1", "sess-2"]
        release_replay.set()
        await asyncio.gather(*workers)
    assert dispatched == ["sess-1", "sess-2", "sess-1"]
    assert {run["status"] for run in service.get_recent_runs()} == {"completed"}
    assert not service.list_pending_commands()
    channels = service._load_state()["channel_tabs"]
    assert channels["oc_ws_chat:omt_first:codex"]["session_id"] == "sess-1"
    assert channels["oc_ws_chat:omt_second:codex"]["session_id"] == "sess-2"
    assert len(channels) == 2
    assert not service._channel_locks["oc_ws_chat:publish-thread"].locked()
    client.delete_reaction_as_user.assert_any_await("om_ws_0", "reaction-om_ws_0")
    assert client.add_reaction_as_user.await_count == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("crash_before_dispatch", [True, False])
async def test_restart_cleans_persisted_busy_reaction(
    tmp_path: Path, crash_before_dispatch: bool
) -> None:
    from unittest.mock import AsyncMock

    from claude_hub.services.feishu_ai_poller import FeishuAiPoller
    from claude_hub.services.feishu_bot import FeishuMessageDedupStore, FeishuReplyReceipt

    manager = _FakeWorkspaceManager()
    checkpoint = asyncio.Event()
    dispatches: list[str] = []

    async def interrupt_at_checkpoint(*args, **kwargs):
        checkpoint.set()
        await asyncio.Future()

    async def dispatch(session, *args):
        dispatches.append(session.id)
        if not crash_before_dispatch and len(dispatches) == 1:
            await interrupt_at_checkpoint()
        return "answer"

    client: Any = SimpleNamespace(
        resolve_record=lambda: SimpleNamespace(open_id="ou_owner"),
        require_send_as_user_scope=lambda **kwargs: None,
        list_messages=AsyncMock(return_value=[]),
        add_reaction_as_user=AsyncMock(return_value="rx_original"),
        delete_reaction_as_user=AsyncMock(),
        reply_as_user=AsyncMock(return_value=FeishuReplyReceipt(message_id="om_final")),
    )

    def make_service():
        service = _make_service(tmp_path, fake_manager=manager, managed_dispatcher=dispatch)
        service._dedup = FeishuMessageDedupStore(tmp_path / "dedup.json")
        service._user_client_factory = lambda cfg: client
        return service

    service = make_service()
    service.update_config({"enabled": True, "owner_open_id": "ou_owner", "provider": "codex"})
    message = _message("om_interrupted")
    service.enqueue_pending_command(message)
    if crash_before_dispatch:
        service._fetch_context_and_refs = AsyncMock(side_effect=interrupt_at_checkpoint)  # type: ignore[method-assign]
    original = FeishuAiPoller(service)
    workers, _ = original._schedule_durable_pending_queue()
    async with asyncio.timeout(5):
        await checkpoint.wait()
    saved = service.get_pending_command(message.message_id)
    assert saved is not None and saved["state"] == "in_flight"
    assert saved["ack_reaction_id"] == "rx_original"
    assert saved.get("dispatch_state") == (None if crash_before_dispatch else "dispatched")

    # Restore the persisted crash snapshot after stopping the original test worker.
    workers[0].cancel()
    await asyncio.gather(*workers, return_exceptions=True)
    service.mark_pending_command_state(
        message.message_id, "in_flight", **{k: v for k, v in saved.items() if k != "state"}
    )
    if crash_before_dispatch:
        service.mark_pending_command_state(message.message_id, "in_flight", dispatch_state=None)
    client.delete_reaction_as_user.reset_mock()
    restarted = make_service()
    poller = FeishuAiPoller(restarted)
    client.delete_reaction_as_user.side_effect = [RuntimeError("temporary failure"), None]
    recovery, _ = poller._schedule_durable_pending_queue()
    await asyncio.gather(*recovery)
    assert restarted.list_pending_commands()[0]["dispatch_state"] == "cleanup_reaction"
    client.add_reaction_as_user.assert_awaited_once_with(message.message_id, "OnIt")
    assert poller._schedule_durable_pending_queue() == ([], [])
    restarted.mark_pending_command_state(message.message_id, "queued", cleanup_retry_at=0)
    recovered, _ = poller._schedule_durable_pending_queue()
    await asyncio.gather(*recovered)

    assert not restarted.list_pending_commands()
    assert len(dispatches) == 1
    assert client.add_reaction_as_user.await_count == (2 if crash_before_dispatch else 1)
    if crash_before_dispatch:
        client.add_reaction_as_user.assert_awaited_with(message.message_id, "DONE")
    assert client.reply_as_user.await_count == int(crash_before_dispatch)
    client.delete_reaction_as_user.assert_awaited_with(message.message_id, "rx_original")
    assert client.delete_reaction_as_user.await_count == 2
    assert restarted.get_recent_runs()[0]["status"] == (
        "completed" if crash_before_dispatch else "interrupted_uncertain"
    )
    assert not restarted._dedup.claim(f"ai_cmd:ou_owner:{message.message_id}")


@pytest.mark.asyncio
async def test_permanent_reaction_cleanup_does_not_block_polling(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import time
    from unittest.mock import AsyncMock

    from claude_hub.services.feishu_ai_poller import FeishuAiPoller
    from claude_hub.services.feishu_bot import FeishuMessageDedupStore, FeishuReplyReceipt
    from claude_hub.services.feishu_user_client import FeishuMessagePage

    cleanup_started, release_cleanup, fresh_dispatched = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    fresh = _message("om_fresh")
    calls: list[str] = []

    async def delete_reaction(message_id, reaction_id):
        if message_id == "om_permanent":
            calls.append(reaction_id)
            cleanup_started.set()
            await release_cleanup.wait()
            raise RuntimeError("reaction message was deleted")

    async def dispatch(session, prompt, turn_id, visible, metadata):
        assert metadata["message_id"] == fresh.message_id
        fresh_dispatched.set()
        return "answer"

    service = _make_service(
        tmp_path, fake_manager=_FakeWorkspaceManager(), managed_dispatcher=dispatch
    )
    service._dedup = FeishuMessageDedupStore(tmp_path / "dedup.json")
    client: Any = SimpleNamespace(
        resolve_record=lambda: SimpleNamespace(open_id="ou_owner"),
        require_send_as_user_scope=lambda **kwargs: None,
        list_messages_page=AsyncMock(return_value=FeishuMessagePage((fresh,), False, "")),
        list_messages=AsyncMock(return_value=[]),
        add_reaction_as_user=AsyncMock(return_value="rx_fresh"),
        delete_reaction_as_user=delete_reaction,
        reply_as_user=AsyncMock(return_value=FeishuReplyReceipt(message_id="om_final")),
    )
    service._user_client_factory = lambda cfg: client
    service.update_config(
        {"enabled": True, "owner_open_id": "ou_owner", "watch_chats": [fresh.chat_id]}
    )
    service.set_watermark(fresh.chat_id, 1)
    state = service._load_state()
    state["pending_queue"] = [
        {
            "message": _message(mid).to_dict(),
            "state": "queued",
            "dispatch_state": "cleanup_reaction",
            "ack_reaction_id": "rx_original",
            "cleanup_retry_at": due,
            "cleanup_done_emoji": "DONE",
        }
        for mid, due in [
            ("om_permanent", 0),
            *((f"om_cooldown_{i}", time.time() + 3600) for i in range(256)),
        ]
    ]
    service._save_state(state)

    poller = FeishuAiPoller(service, max_concurrent_dispatches=1)
    try:
        async with asyncio.timeout(5):
            assert fresh.message_id in await poller.poll_once()
            await cleanup_started.wait()
            await fresh_dispatched.wait()
    finally:
        release_cleanup.set()
        await poller.wait_for_inflight()
    assert client.reply_as_user.await_count == 1
    assert len(service.list_pending_commands()) == 257

    # Recreating the poller preserves both the delay and the attempt budget.
    for completed_attempts in (1, 2):
        poller = FeishuAiPoller(service)
        pending = service.get_pending_command("om_permanent")
        assert pending is not None and pending["cleanup_attempts"] == completed_attempts
        assert pending["cleanup_retry_at"] > time.time()
        assert poller._schedule_durable_pending_queue() == ([], [])
        service.mark_pending_command_state("om_permanent", "queued", cleanup_retry_at=0)
        cleanup, _ = poller._schedule_durable_pending_queue()
        await asyncio.gather(*cleanup)
    assert service.get_pending_command("om_permanent") is None
    assert calls == ["rx_original"] * 3
    assert [call.args for call in client.add_reaction_as_user.await_args_list] == [
        (fresh.message_id, "OnIt"),
        (fresh.message_id, "DONE"),
    ]
    assert "Exhausted /ai reaction cleanup attempts for om_permanent" in caplog.text
    assert poller._schedule_durable_pending_queue() == ([], [])


@pytest.fixture()
def isolated_presets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> EnvPresetManager:
    """Keep the env-preset store inside ``tmp_path`` for the reuse-path tests."""
    manager = EnvPresetManager(path=tmp_path / "env_presets.json")
    monkeypatch.setattr(resolver_module, "env_preset_manager", manager)
    return manager


@pytest.mark.asyncio
async def test_reuse_hot_switches_the_env_preset_and_drops_the_previous_variables(
    tmp_path: Path, isolated_presets: EnvPresetManager
) -> None:
    """A changed or cleared ``env_preset`` must reach an already-mapped ``/ai`` tab."""
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg = service.get_config()
    message = _message()

    def parsed_with_preset(preset_id: str) -> Any:
        parsed = parse_ai_command(
            "/ai do the thing",
            default_provider=AgentType.CODEX,
            default_model="gpt-5.4",
            default_reasoning_effort="high",
            default_env_preset=preset_id,
        )
        assert parsed is not None
        return parsed

    # First turn provisions the session with the selected preset applied.
    tab_id = await service._ensure_execution_tab(
        message, parsed_with_preset("local-proxy-7890"), cfg
    )
    provision_env = manager.provision_calls[0]["env"]
    assert provision_env["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert service._channel_record_for_tab(tab_id)["env_preset"] == "local-proxy-7890"

    switched: list[tuple[str, dict[str, str]]] = []

    async def fake_switch_managed_env(session_id: str, env: Mapping[str, str]) -> None:
        switched.append((session_id, dict(env)))
        manager.sessions[session_id].env = dict(env)

    service._switch_managed_env = fake_switch_managed_env  # type: ignore[method-assign, assignment]

    # Switching the preset replaces the previous preset's variables on the live tab.
    reused = await service._ensure_execution_tab(
        message, parsed_with_preset("socks-proxy-1080"), cfg
    )
    assert reused == tab_id
    assert len(manager.provision_calls) == 1, "a preset change must hot-switch, not re-provision"
    socks_env = switched[0][1]
    assert socks_env["ALL_PROXY"] == "socks5://127.0.0.1:1080"
    assert "HTTP_PROXY" not in socks_env, "the previous preset's proxy must not survive the switch"
    assert service._channel_record_for_tab(tab_id)["env_preset"] == "socks-proxy-1080"

    # Clearing the preset removes its variables instead of leaving them active.
    cleared = await service._ensure_execution_tab(message, parsed_with_preset(""), cfg)
    assert cleared == tab_id
    assert len(switched) == 2, "clearing a preset must reconcile the live session env"
    cleared_env = switched[1][1]
    assert "ALL_PROXY" not in cleared_env, "a cleared preset must not leave its proxy behind"
    assert "HTTP_PROXY" not in cleared_env
    assert cleared_env["CODEX_MODEL"] == "gpt-5.4"
    assert "env_preset" not in service._channel_record_for_tab(tab_id)


def _parsed_with(
    preset_id: str,
    *,
    provider: AgentType = AgentType.CLAUDE,
    model: str = "claude-sonnet-4-5",
) -> Any:
    parsed = parse_ai_command(
        "/ai do the thing",
        default_provider=provider,
        default_model=model,
        default_reasoning_effort="",
        default_env_preset=preset_id,
    )
    assert parsed is not None
    return parsed


def _capture_env_switches(service: Any, manager: _FakeWorkspaceManager) -> list[dict[str, str]]:
    switched: list[dict[str, str]] = []

    async def fake_switch_managed_env(session_id: str, env: Mapping[str, str]) -> None:
        switched.append(dict(env))
        manager.sessions[session_id].env = dict(env)

    service._switch_managed_env = fake_switch_managed_env  # type: ignore[method-assign, assignment]
    return switched


def _clean_session_env(manager: _FakeWorkspaceManager, session_id: str) -> None:
    """Store a provisioned/switched env the way a live tab does.

    ``TTYDProcess._clean_env`` runs ``with_proxy_env_aliases``, so a real tab holds
    both ``HTTP_PROXY`` and ``http_proxy``. The fake tab must do the same or the
    case-alias regressions below cannot be reproduced.
    """
    session = manager.sessions[session_id]
    session.env = with_proxy_env_aliases(dict(session.env))


def _capture_cleaned_env_switches(
    service: Any, manager: _FakeWorkspaceManager
) -> list[dict[str, str]]:
    """Like ``_capture_env_switches`` but applies the tab's ``_clean_env`` aliases."""
    switched: list[dict[str, str]] = []

    async def fake_switch_managed_env(session_id: str, env: Mapping[str, str]) -> None:
        switched.append(dict(env))
        manager.sessions[session_id].env = with_proxy_env_aliases(dict(env))

    service._switch_managed_env = fake_switch_managed_env  # type: ignore[method-assign, assignment]
    return switched


@pytest.mark.asyncio
async def test_a_custom_claude_preset_replaces_the_stock_default_endpoint(
    tmp_path: Path, isolated_presets: EnvPresetManager
) -> None:
    """A tab launched on the stock Claude env must not keep that endpoint.

    The live tab env used to outrank the preset (``base_env`` wins by contract), so
    adding a custom endpoint preset injected its auth token while requests still
    went to the default endpoint.
    """
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg = service.get_config()
    message = _message()

    tab_id = await service._ensure_execution_tab(message, _parsed_with(""), cfg)
    provision_env = manager.provision_calls[0]["env"]
    assert provision_env["ANTHROPIC_BASE_URL"] == DEFAULT_CLAUDE_LAUNCH_ENV["ANTHROPIC_BASE_URL"]

    isolated_presets.create_preset(
        name="Custom endpoint",
        text="ANTHROPIC_BASE_URL=https://custom.example/v1\nANTHROPIC_AUTH_TOKEN=sk-custom",
        preset_id="custom-endpoint",
    )
    switched = _capture_env_switches(service, manager)

    reused = await service._ensure_execution_tab(message, _parsed_with("custom-endpoint"), cfg)

    assert reused == tab_id
    assert switched, "the custom preset must hot-switch the existing tab"
    env = switched[0]
    assert (
        env["ANTHROPIC_BASE_URL"] == "https://custom.example/v1"
    ), "the stale default endpoint must not outrank the selected preset"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "sk-custom"
    record = service._channel_record_for_tab(tab_id)
    assert record["env_preset_keys"] == "ANTHROPIC_AUTH_TOKEN,ANTHROPIC_BASE_URL"


@pytest.mark.asyncio
async def test_a_preset_pinned_maso_endpoint_reprovisions_instead_of_switching(
    tmp_path: Path, isolated_presets: EnvPresetManager
) -> None:
    """A live MASO transport cannot be rebound, so a pinned endpoint re-provisions."""
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg = service.get_config()
    message = _message()

    first = _parsed_with("", provider=AgentType.MASO, model="flash-model")
    tab_id = await service._ensure_execution_tab(message, first, cfg)
    assert len(manager.provision_calls) == 1
    assert "MASO_BASE_URL" not in manager.provision_calls[0]["env"]

    isolated_presets.create_preset(
        name="Pinned MASO",
        text="MASO_BASE_URL=https://preset.example/v1",
        preset_id="maso-pinned-endpoint",
    )

    second = _parsed_with("maso-pinned-endpoint", provider=AgentType.MASO, model="flash-model")
    new_tab_id = await service._ensure_execution_tab(message, second, cfg)

    assert len(manager.provision_calls) == 2, "a pinned preset endpoint must re-provision"
    assert manager.provision_calls[1]["env"]["MASO_BASE_URL"] == "https://preset.example/v1"
    assert new_tab_id != tab_id


@pytest.mark.asyncio
async def test_a_preset_deleted_after_parsing_keeps_the_model_and_defaults(
    tmp_path: Path, isolated_presets: EnvPresetManager
) -> None:
    """A dead preset must not empty the launch env.

    ``parsed.effective_env`` re-resolves the preset lazily, so a preset deleted
    between parsing and launch used to fall back to ``{}`` and drop the model,
    effort and provider defaults as well.
    """
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg = service.get_config()
    message = _message()
    isolated_presets.create_preset(
        name="Ephemeral endpoint",
        text="ANTHROPIC_BASE_URL=https://gone.example/v1\nANTHROPIC_AUTH_TOKEN=sk-gone",
        preset_id="ephemeral-endpoint",
    )
    parsed = _parsed_with("ephemeral-endpoint")
    assert isolated_presets.delete_preset("ephemeral-endpoint")

    await service._ensure_execution_tab(message, parsed, cfg)

    env = manager.provision_calls[0]["env"]
    assert env["ANTHROPIC_MODEL"] == "claude-sonnet-4-5", "the model must survive the degradation"
    assert env["ANTHROPIC_BASE_URL"] == DEFAULT_CLAUDE_LAUNCH_ENV["ANTHROPIC_BASE_URL"]
    assert "ANTHROPIC_AUTH_TOKEN" not in env, "a dead preset must contribute nothing"


@pytest.mark.asyncio
async def test_an_unchanged_proxy_preset_does_not_respawn_the_session(
    tmp_path: Path, isolated_presets: EnvPresetManager
) -> None:
    """Proxy case aliases must not look like an env change on every turn."""
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg = service.get_config()
    message = _message()
    parsed = _parsed_with("local-proxy-7890", provider=AgentType.CODEX, model="gpt-5.4")

    tab_id = await service._ensure_execution_tab(message, parsed, cfg)
    _clean_session_env(manager, "sess-1")
    live = manager.sessions["sess-1"].env
    assert live["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert live["http_proxy"] == "http://127.0.0.1:7890", "a live tab aliases proxy case"
    switched = _capture_env_switches(service, manager)

    assert await service._ensure_execution_tab(message, parsed, cfg) == tab_id
    assert switched == [], "an unchanged proxy preset must not respawn the session"


@pytest.mark.asyncio
async def test_switching_a_proxy_preset_drops_the_previous_case_aliases(
    tmp_path: Path, isolated_presets: EnvPresetManager
) -> None:
    """``local-proxy-7890`` -> ``socks-proxy-1080`` must not keep the old proxy."""
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg = service.get_config()
    message = _message()

    tab_id = await service._ensure_execution_tab(
        message, _parsed_with("local-proxy-7890", provider=AgentType.CODEX, model="gpt-5.4"), cfg
    )
    _clean_session_env(manager, "sess-1")
    switched = _capture_cleaned_env_switches(service, manager)

    assert (
        await service._ensure_execution_tab(
            message,
            _parsed_with("socks-proxy-1080", provider=AgentType.CODEX, model="gpt-5.4"),
            cfg,
        )
        == tab_id
    )

    assert len(switched) == 1, "a changed proxy preset must hot-switch the tab"
    merged = switched[0]
    assert merged["ALL_PROXY"] == "socks5://127.0.0.1:1080"
    assert "HTTP_PROXY" not in merged and "http_proxy" not in merged
    assert "HTTPS_PROXY" not in merged and "https_proxy" not in merged
    live = manager.sessions["sess-1"].env
    assert live["ALL_PROXY"] == live["all_proxy"] == "socks5://127.0.0.1:1080"
    assert "HTTP_PROXY" not in live and "http_proxy" not in live


@pytest.mark.asyncio
async def test_clearing_a_proxy_preset_removes_every_case_alias(
    tmp_path: Path, isolated_presets: EnvPresetManager
) -> None:
    """``local-proxy-7890`` -> ``''`` must remove both spellings, not resurrect them."""
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg = service.get_config()
    message = _message()

    tab_id = await service._ensure_execution_tab(
        message, _parsed_with("local-proxy-7890", provider=AgentType.CODEX, model="gpt-5.4"), cfg
    )
    _clean_session_env(manager, "sess-1")
    switched = _capture_cleaned_env_switches(service, manager)

    assert (
        await service._ensure_execution_tab(
            message, _parsed_with("", provider=AgentType.CODEX, model="gpt-5.4"), cfg
        )
        == tab_id
    )

    assert len(switched) == 1, "clearing the preset must reconcile the tab"
    live = manager.sessions["sess-1"].env
    for key in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        assert key not in live, f"{key} must not survive a cleared proxy preset"
    assert live["CODEX_MODEL"] == "gpt-5.4"


@pytest.mark.asyncio
async def test_clearing_a_custom_endpoint_restores_the_default_claude_env(
    tmp_path: Path, isolated_presets: EnvPresetManager
) -> None:
    """``''`` -> custom endpoint preset -> ``''`` must return to the default env."""
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg = service.get_config()
    message = _message()

    tab_id = await service._ensure_execution_tab(message, _parsed_with(""), cfg)
    assert (
        manager.provision_calls[0]["env"]["ANTHROPIC_BASE_URL"]
        == DEFAULT_CLAUDE_LAUNCH_ENV["ANTHROPIC_BASE_URL"]
    )
    switched = _capture_env_switches(service, manager)
    isolated_presets.create_preset(
        name="Custom endpoint",
        text="ANTHROPIC_BASE_URL=https://custom.example/v1\nANTHROPIC_AUTH_TOKEN=sk-custom",
        preset_id="custom-endpoint",
    )

    assert (
        await service._ensure_execution_tab(message, _parsed_with("custom-endpoint"), cfg) == tab_id
    )
    assert switched[0]["ANTHROPIC_BASE_URL"] == "https://custom.example/v1"

    assert await service._ensure_execution_tab(message, _parsed_with(""), cfg) == tab_id
    restored = switched[1]
    assert (
        restored["ANTHROPIC_BASE_URL"] == DEFAULT_CLAUDE_LAUNCH_ENV["ANTHROPIC_BASE_URL"]
    ), "clearing the preset must restore the default endpoint a fresh tab would get"
    assert "ANTHROPIC_AUTH_TOKEN" not in restored
    assert restored["ANTHROPIC_MODEL"] == "claude-sonnet-4-5"


@pytest.mark.asyncio
async def test_editing_or_deleting_a_preset_replaces_its_applied_variables(
    tmp_path: Path, isolated_presets: EnvPresetManager
) -> None:
    """Recorded key names make in-place preset edits and deletions take effect."""
    manager = _FakeWorkspaceManager()
    service = _make_service(tmp_path, fake_manager=manager)
    service.update_config({"enabled": True, "cwd": str(tmp_path)})
    cfg = service.get_config()
    message = _message()
    isolated_presets.create_preset(
        name="Editable proxy",
        text="HTTP_PROXY=http://proxy-a:1",
        preset_id="editable-proxy",
    )
    parsed = _parsed_with("editable-proxy", provider=AgentType.CODEX, model="gpt-5.4")

    tab_id = await service._ensure_execution_tab(message, parsed, cfg)
    assert manager.provision_calls[0]["env"]["HTTP_PROXY"] == "http://proxy-a:1"
    switched = _capture_env_switches(service, manager)

    # In-place edit: same id, same key, new value.
    isolated_presets.update_preset("editable-proxy", text="HTTP_PROXY=http://proxy-b:2")
    assert await service._ensure_execution_tab(message, parsed, cfg) == tab_id
    assert (
        switched[0]["HTTP_PROXY"] == "http://proxy-b:2"
    ), "an edited preset must replace the value applied earlier"

    # Deletion: the recorded key names still identify what to remove.
    isolated_presets.delete_preset("editable-proxy")
    assert await service._ensure_execution_tab(message, parsed, cfg) == tab_id
    assert "HTTP_PROXY" not in switched[1], "a deleted preset must not leave its proxy behind"
    assert "env_preset_keys" not in service._channel_record_for_tab(tab_id)
