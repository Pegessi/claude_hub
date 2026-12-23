import asyncio
import importlib
import json
import socket
import subprocess
import uuid
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from pytest import MonkeyPatch
from starlette.types import Message, Scope

from claude_hub.api.tabs import router as tabs_router
from claude_hub.auth.dependencies import get_current_user
from claude_hub.models import (
    AgentRuntimeStatus,
    AgentType,
    ExecutionTarget,
    SessionKind,
    TerminalAgentStatus,
    TerminalTab,
    User,
)
from claude_hub.services.chat_sidebar_preferences import ChatSidebarPreferencesStore
from claude_hub.services.ttyd_manager import (
    TabLimitExceededError,
    TabStartupTimeoutError,
    TTYDManager,
)

api_tabs_module = importlib.import_module("claude_hub.api.tabs")
ttyd_manager_module = importlib.import_module("claude_hub.services.ttyd_manager")


async def _post_tab_then_disconnect(
    create_started: asyncio.Event,
    *,
    on_disconnect: Callable[[], None] | None = None,
    wait_before_disconnect_delivery: asyncio.Event | None = None,
) -> list[Message]:
    """Invoke the tabs router with a real ASGI http.disconnect message."""
    app = FastAPI()
    app.include_router(tabs_router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="local", name="Local User", email="local@localhost", avatar_url=None
    )
    payload = json.dumps(
        {
            "name": "proxy-ab-controlled",
            "agent_type": "codex",
            "session_kind": "chat",
            "cwd": "/tmp/proxy-ab-controlled",
            "env": {"CODEX_MODEL": "example-model-dedfefd51120"},
        }
    ).encode()
    incoming: asyncio.Queue[Message] = asyncio.Queue()
    await incoming.put({"type": "http.request", "body": payload, "more_body": False})
    sent: list[Message] = []

    async def receive() -> Message:
        message = await incoming.get()
        if message["type"] == "http.disconnect":
            if on_disconnect is not None:
                on_disconnect()
            if wait_before_disconnect_delivery is not None:
                await wait_before_disconnect_delivery.wait()
        return message

    async def send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/tabs",
        "raw_path": b"/api/tabs",
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8173),
        "root_path": "",
        "state": {},
    }
    request_task = asyncio.create_task(app(scope, receive, send))
    await create_started.wait()
    await incoming.put({"type": "http.disconnect"})
    await request_task
    return sent


@pytest.mark.asyncio
async def test_list_tabs_empty(client: AsyncClient) -> None:
    """Test that listing tabs returns an empty list when no tabs exist."""
    response = await client.get("/api/tabs")
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data, list)


@pytest.mark.asyncio
async def test_create_tab_rejects_retired_agent_session_kind(client: AsyncClient) -> None:
    response = await client.post(
        "/api/tabs",
        json={
            "name": "Retired Agent Surface",
            "agent_type": "claude",
            "session_kind": "agent",
        },
    )

    assert response.status_code == 422
    assert "session_kind" in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload_solo", "expected_solo"),
    [
        (None, True),
        (False, False),
        (True, True),
    ],
)
async def test_create_tab_antigravity_defaults_solo_mode_and_preserves_explicit_false(
    client: AsyncClient,
    monkeypatch: MonkeyPatch,
    payload_solo: bool | None,
    expected_solo: bool,
) -> None:
    captured: dict[str, object] = {}

    async def fake_create_tab(**kwargs: object) -> TerminalTab:
        captured.update(kwargs)
        return TerminalTab(
            id="agy-tab",
            name=str(kwargs["name"]),
            cwd="/tmp",
            solo_mode=bool(kwargs["solo_mode"]),
            agent_type=AgentType.ANTIGRAVITY,
            session_kind=SessionKind.CHAT,
            target=ExecutionTarget.LOCAL,
            port=12345,
            created_at=datetime.now(),
            is_active=True,
        )

    monkeypatch.setattr("claude_hub.api.tabs.ttyd_manager.create_tab", fake_create_tab)
    body: dict[str, object] = {
        "name": "Antigravity Chat",
        "agent_type": "antigravity",
        "session_kind": "chat",
    }
    if payload_solo is not None:
        body["solo_mode"] = payload_solo

    response = await client.post("/api/tabs", json=body)

    assert response.status_code == 201, response.text
    assert captured["agent_type"] == AgentType.ANTIGRAVITY
    assert captured["solo_mode"] is expected_solo
    assert response.json()["solo_mode"] is expected_solo


@pytest.mark.asyncio
async def test_create_tab_timeout_returns_gateway_timeout(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    async def fake_create_tab(**kwargs: object) -> TerminalTab:
        raise TabStartupTimeoutError("tab startup timed out after 15s")

    monkeypatch.setattr("claude_hub.api.tabs.ttyd_manager.create_tab", fake_create_tab)

    response = await client.post("/api/tabs", json={"name": "Timed out", "agent_type": "terminal"})

    assert response.status_code == 504
    assert response.json() == {"detail": "tab startup timed out after 15s"}


@pytest.mark.asyncio
async def test_create_tab_asgi_disconnect_cancels_and_waits_for_rollback(
    monkeypatch: MonkeyPatch,
) -> None:
    create_started = asyncio.Event()
    rollback_completed = asyncio.Event()
    captured: dict[str, object] = {}

    async def fake_create_tab(**kwargs: object) -> TerminalTab:
        captured.update(kwargs)
        create_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            rollback_completed.set()
        raise AssertionError("unreachable after cancellation")

    monkeypatch.setattr("claude_hub.api.tabs.ttyd_manager.create_tab", fake_create_tab)

    sent = await _post_tab_then_disconnect(create_started)

    assert rollback_completed.is_set()
    assert captured["agent_type"] == AgentType.CODEX
    session_kind = captured["session_kind"]
    assert isinstance(session_kind, SessionKind)
    assert session_kind.value == "chat"
    assert captured["cwd"] == "/tmp/proxy-ab-controlled"
    assert captured["env"] == {"CODEX_MODEL": "example-model-dedfefd51120"}
    response_start = next(message for message in sent if message["type"] == "http.response.start")
    assert response_start["status"] == 499


@pytest.mark.asyncio
async def test_create_tab_disconnect_rolls_back_create_completed_before_response(
    monkeypatch: MonkeyPatch,
) -> None:
    create_started = asyncio.Event()
    allow_create = asyncio.Event()
    create_completed = asyncio.Event()
    deleted: list[str] = []
    created = TerminalTab(
        id="completed-before-disconnect-response",
        name="proxy-ab-controlled",
        shell="codex",
        cwd="/tmp/proxy-ab-controlled",
        solo_mode=False,
        agent_type=AgentType.CODEX,
        target=ExecutionTarget.LOCAL,
        remote_profile_id=None,
        remote_cwd=None,
        remote_reconnect=True,
        port=12017,
        created_at=datetime.now(),
        is_active=True,
        workspace_id=None,
    )

    async def fake_create_tab(**kwargs: object) -> TerminalTab:
        create_started.set()
        await allow_create.wait()
        create_completed.set()
        return created

    async def fake_delete_tab(tab_id: str) -> bool:
        deleted.append(tab_id)
        return True

    monkeypatch.setattr("claude_hub.api.tabs.ttyd_manager.create_tab", fake_create_tab)
    monkeypatch.setattr("claude_hub.api.tabs.ttyd_manager.delete_tab", fake_delete_tab)

    sent = await _post_tab_then_disconnect(
        create_started,
        on_disconnect=allow_create.set,
        wait_before_disconnect_delivery=create_completed,
    )

    assert deleted == [created.id]
    response_start = next(message for message in sent if message["type"] == "http.response.start")
    assert response_start["status"] == 499


@pytest.mark.asyncio
@pytest.mark.skipif(
    ttyd_manager_module.shutil.which("tmux") is None
    or ttyd_manager_module.shutil.which("ttyd") is None,
    reason="tmux and ttyd are required",
)
async def test_create_tab_handler_cancellation_rolls_back_real_owned_resources(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """Server-side handler cancellation cannot leave its child create running."""
    socket_name = f"ch-asgi-cancel-{uuid.uuid4().hex[:8]}"
    tmux_tmp = Path("/tmp") / f"ch-tmux-{uuid.uuid4().hex[:8]}"
    tmux_tmp.mkdir(mode=0o700)
    home = tmp_path / "home"
    xdg_config = tmp_path / "xdg-config"
    runtime = tmp_path / "runtime"
    for directory in (home, xdg_config, runtime):
        directory.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))
    monkeypatch.setenv("CLAUDE_HUB_TMUX_SOCKET", socket_name)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmux_tmp))
    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", runtime / "tabs.json")
    monkeypatch.setattr(ttyd_manager_module, "ORDER_FILE", runtime / "tab_order.json")
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", runtime / "launch_env")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(ttyd_manager_module.settings, "ttyd_base_port", port)
    manager = TTYDManager()
    monkeypatch.setattr(api_tabs_module, "ttyd_manager", manager)

    app = FastAPI()
    app.include_router(tabs_router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="local", name="Local User", email="local@localhost", avatar_url=None
    )
    payload = json.dumps(
        {"name": "cancelled-handler", "agent_type": "terminal", "cwd": str(tmp_path)}
    ).encode()
    incoming: asyncio.Queue[Message] = asyncio.Queue()
    await incoming.put({"type": "http.request", "body": payload, "more_body": False})

    async def receive() -> Message:
        return await incoming.get()

    async def send(message: Message) -> None:
        pytest.fail(f"cancelled handler must not commit a response: {message}")

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/tabs",
        "raw_path": b"/api/tabs",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8173),
        "root_path": "",
        "state": {},
    }
    handler_task = asyncio.create_task(app(scope, receive, send))
    owned_session = ""
    try:
        for _ in range(200):
            listed = subprocess.run(
                ttyd_manager_module.tmux_command("list-sessions", "-F", "#{session_name}"),
                capture_output=True,
                text=True,
                check=False,
            )
            owned = [
                name
                for name in listed.stdout.splitlines()
                if name.startswith(ttyd_manager_module.TMUX_SESSION_PREFIX)
                and name != "__tmux_server_keepalive__"
            ]
            if owned:
                owned_session = owned[0]
                break
            await asyncio.sleep(0.01)
        assert owned_session

        handler_task.cancel()
        await asyncio.sleep(0)
        handler_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await handler_task

        assert manager.processes == {}
        assert manager._tab_order == []
        assert (
            subprocess.run(
                ttyd_manager_module.tmux_command("has-session", "-t", owned_session),
                capture_output=True,
                check=False,
            ).returncode
            != 0
        )
        assert ttyd_manager_module._is_local_port_available(port) is True
    finally:
        if not handler_task.done():
            handler_task.cancel()
            with suppress(asyncio.CancelledError):
                await handler_task
        for tab_id in list(manager.processes):
            await manager.delete_tab(tab_id)
        subprocess.run(
            ttyd_manager_module.tmux_command("kill-server"), capture_output=True, check=False
        )
        ttyd_manager_module.shutil.rmtree(tmux_tmp, ignore_errors=True)


@pytest.mark.asyncio
async def test_update_tab_order_route_not_shadowed(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    """Test that the static order route is not handled as a tab ID update."""
    captured_order: list[str] = []

    def fake_set_tab_order(tab_ids: list[str]) -> None:
        captured_order.extend(tab_ids)

    monkeypatch.setattr("claude_hub.api.tabs.ttyd_manager.set_tab_order", fake_set_tab_order)

    response = await client.put("/api/tabs/order", json={"tab_ids": []})

    assert response.status_code == 200
    assert response.json() == {"success": True}
    assert captured_order == []


def _sidebar_process(
    tab_id: str,
    *,
    session_kind: SessionKind = SessionKind.CHAT,
    workspace_id: str | None = None,
    subagent_id: str | None = None,
    parent_tab_id: str | None = None,
    archived: bool = False,
) -> SimpleNamespace:
    """The Chat-pin filter reads runtime records, not full tab schemas.

    ``archived`` is carried even though the filter does not branch on it: a pin
    has to survive archiving, and the record is where that fact lives.
    """
    return SimpleNamespace(
        tab_id=tab_id,
        session_kind=session_kind,
        workspace_id=workspace_id,
        subagent_id=subagent_id,
        parent_tab_id=parent_tab_id,
        archived=archived,
    )


def _patch_sidebar_processes(
    monkeypatch: MonkeyPatch, processes: dict[str, SimpleNamespace]
) -> None:
    monkeypatch.setattr("claude_hub.api.tabs.ttyd_manager.processes", processes)


@pytest.mark.asyncio
async def test_sidebar_preferences_pin_is_server_persisted_and_filtered(
    client: AsyncClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    store = ChatSidebarPreferencesStore(tmp_path)
    tabs = [
        _sidebar_process("chat"),
        _sidebar_process("terminal", session_kind=SessionKind.TERMINAL),
        _sidebar_process("managed", workspace_id="workspace"),
    ]
    monkeypatch.setattr("claude_hub.api.tabs.chat_sidebar_preferences.get_store", lambda: store)
    _patch_sidebar_processes(monkeypatch, {tab.tab_id: tab for tab in tabs})

    pinned = await client.put("/api/tabs/sidebar-preferences/pins/chat", json={"pinned": True})
    assert pinned.status_code == 200
    assert pinned.json() == {"pinned_tab_ids": ["chat"]}
    assert store.get_pinned("local") == ["chat"]

    for invalid_id in ("terminal", "managed", "missing"):
        response = await client.put(
            f"/api/tabs/sidebar-preferences/pins/{invalid_id}", json={"pinned": True}
        )
        assert response.status_code == 404

    # A second API read sees the durable value, while an idempotent unpin does
    # not need the tab to remain active.
    reloaded = await client.get("/api/tabs/sidebar-preferences")
    assert reloaded.json() == {"pinned_tab_ids": ["chat"]}
    unpinned = await client.put("/api/tabs/sidebar-preferences/pins/chat", json={"pinned": False})
    assert unpinned.json() == {"pinned_tab_ids": []}


@pytest.mark.asyncio
async def test_sidebar_preferences_keep_archived_pins_and_migrate_browser_once(
    client: AsyncClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    store = ChatSidebarPreferencesStore(tmp_path)
    processes = [
        _sidebar_process("active"),
        _sidebar_process("archived", archived=True),
    ]
    monkeypatch.setattr("claude_hub.api.tabs.chat_sidebar_preferences.get_store", lambda: store)
    _patch_sidebar_processes(monkeypatch, {tab.tab_id: tab for tab in processes})

    migrated = await client.post(
        "/api/tabs/sidebar-preferences/migrate-browser-pins",
        json={"pinned_tab_ids": ["active", "archived", "missing", "active"]},
    )
    repeated = await client.post(
        "/api/tabs/sidebar-preferences/migrate-browser-pins",
        json={"pinned_tab_ids": ["missing-later"]},
    )

    assert migrated.json() == {"pinned_tab_ids": ["active", "archived"]}
    assert repeated.json() == migrated.json()
    assert (await client.get("/api/tabs/sidebar-preferences")).json() == migrated.json()


@pytest.mark.asyncio
async def test_delete_tab_cleans_server_pin_without_misreporting_cleanup_failure(
    client: AsyncClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    store = ChatSidebarPreferencesStore(tmp_path)
    store.set_pinned("local", "chat", True)

    async def fake_delete_tab(tab_id: str) -> bool:
        return tab_id == "chat"

    monkeypatch.setattr("claude_hub.api.tabs.ttyd_manager.delete_tab", fake_delete_tab)
    monkeypatch.setattr("claude_hub.api.tabs.chat_sidebar_preferences.get_store", lambda: store)

    response = await client.delete("/api/tabs/chat")

    assert response.status_code == 204
    assert store.get_pinned("local") == []

    monkeypatch.setattr(store, "remove_tab", lambda _tab_id: (_ for _ in ()).throw(OSError()))
    response = await client.delete("/api/tabs/chat")
    assert response.status_code == 204


@pytest.mark.asyncio
async def test_duplicate_tab_route_preserves_solo_mode(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    captured_tab_ids: list[str] = []

    async def fake_duplicate_tab(tab_id: str) -> TerminalTab:
        captured_tab_ids.append(tab_id)
        return TerminalTab(
            id="copy-id",
            name="Codex (copy)",
            shell="codex",
            cwd="/tmp",
            solo_mode=True,
            agent_type=AgentType.CODEX,
            target=ExecutionTarget.LOCAL,
            remote_profile_id=None,
            remote_cwd=None,
            remote_reconnect=True,
            port=12345,
            created_at=datetime.now(),
            is_active=True,
            workspace_id=None,
            workspace_name=None,
            workspace_role=None,
        )

    monkeypatch.setattr(
        "claude_hub.api.tabs.ttyd_manager.duplicate_tab",
        fake_duplicate_tab,
    )

    response = await client.post("/api/tabs/source-id/duplicate")

    assert response.status_code == 201
    assert captured_tab_ids == ["source-id"]
    data = response.json()
    assert data["name"] == "Codex (copy)"
    assert data["solo_mode"] is True
    assert data["agent_type"] == "codex"


@pytest.mark.asyncio
async def test_duplicate_tab_route_returns_404_for_missing_tab(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    async def fake_duplicate_tab(tab_id: str) -> None:
        return None

    monkeypatch.setattr(
        "claude_hub.api.tabs.ttyd_manager.duplicate_tab",
        fake_duplicate_tab,
    )

    response = await client.post("/api/tabs/missing-id/duplicate")

    assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["duplicate", "unarchive"])
async def test_tab_routes_return_429_with_reason_at_live_tab_limit(
    client: AsyncClient, monkeypatch: MonkeyPatch, action: str
) -> None:
    async def fake_at_limit(tab_id: str) -> None:
        raise TabLimitExceededError("live tab limit reached (200)")

    monkeypatch.setattr(f"claude_hub.api.tabs.ttyd_manager.{action}_tab", fake_at_limit)

    response = await client.post(f"/api/tabs/source-id/{action}")

    assert response.status_code == 429
    assert response.json()["detail"] == "live tab limit reached (200)"


@pytest.mark.asyncio
async def test_switch_env_route_returns_404_for_missing_tab(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    async def fake_switch_env(tab_id: str, env, solo_mode=None):
        raise KeyError(tab_id)

    monkeypatch.setattr(
        "claude_hub.api.tabs.ttyd_manager.switch_env",
        fake_switch_env,
    )

    response = await client.post(
        "/api/tabs/missing-id/switch-env",
        json={"env": {"ANTHROPIC_MODEL": "x"}},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_switch_env_route_returns_400_for_invalid_tab(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    async def fake_switch_env(tab_id: str, env, solo_mode=None):
        raise ValueError("switch_env is only supported for Claude tabs")

    monkeypatch.setattr(
        "claude_hub.api.tabs.ttyd_manager.switch_env",
        fake_switch_env,
    )

    response = await client.post(
        "/api/tabs/codex-tab/switch-env",
        json={"env": {"ANTHROPIC_MODEL": "x"}},
    )
    assert response.status_code == 400
    assert "Claude tabs" in response.json()["detail"]


@pytest.mark.asyncio
async def test_switch_env_route_returns_200_on_success(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    async def fake_switch_env(tab_id: str, env, solo_mode=None):
        return TerminalTab(
            id=tab_id,
            name="Switched",
            shell=None,
            cwd=None,
            solo_mode=bool(solo_mode),
            agent_type=AgentType.CLAUDE,
            target=ExecutionTarget.LOCAL,
            remote_profile_id=None,
            remote_cwd=None,
            remote_reconnect=True,
            port=12345,
            created_at=datetime.now(),
            is_active=True,
            workspace_id=None,
            workspace_name=None,
            workspace_role=None,
            env=env,
        )

    monkeypatch.setattr(
        "claude_hub.api.tabs.ttyd_manager.switch_env",
        fake_switch_env,
    )

    response = await client.post(
        "/api/tabs/live-tab/switch-env",
        json={"env": {"ANTHROPIC_MODEL": "claude-opus"}, "solo_mode": True},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == "live-tab"
    assert data["solo_mode"] is True
    assert data["env"]["ANTHROPIC_MODEL"] == "claude-opus"


@pytest.mark.asyncio
async def test_archive_tab_route_returns_404_for_missing_tab(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    async def fake_archive_tab(tab_id: str) -> None:
        return None

    monkeypatch.setattr(
        "claude_hub.api.tabs.ttyd_manager.archive_tab",
        fake_archive_tab,
    )

    response = await client.post("/api/tabs/missing-id/archive")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_unarchive_tab_route_returns_404_for_missing_tab(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    async def fake_unarchive_tab(tab_id: str) -> None:
        return None

    monkeypatch.setattr(
        "claude_hub.api.tabs.ttyd_manager.unarchive_tab",
        fake_unarchive_tab,
    )

    response = await client.post("/api/tabs/missing-id/unarchive")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_archived_route_not_shadowed(client: AsyncClient, monkeypatch: MonkeyPatch) -> None:
    """GET /api/tabs/archived must list archived tabs, not treat "archived" as a tab id."""
    monkeypatch.setattr(
        "claude_hub.api.tabs.ttyd_manager.list_archived_tabs",
        lambda: [],
    )

    response = await client.get("/api/tabs/archived")

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_archive_tab_route_returns_archived_tab(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    archived_at = datetime.now()

    async def fake_archive_tab(tab_id: str) -> TerminalTab:
        return TerminalTab(
            id=tab_id,
            name="Archived",
            shell=None,
            cwd=None,
            solo_mode=False,
            agent_type=AgentType.CLAUDE,
            target=ExecutionTarget.LOCAL,
            remote_profile_id=None,
            remote_cwd=None,
            remote_reconnect=True,
            port=12345,
            created_at=datetime.now(),
            is_active=False,
            workspace_id=None,
            workspace_name=None,
            workspace_role=None,
            archived=True,
            archived_at=archived_at,
        )

    monkeypatch.setattr(
        "claude_hub.api.tabs.ttyd_manager.archive_tab",
        fake_archive_tab,
    )

    response = await client.post("/api/tabs/live-tab/archive")

    assert response.status_code == 200
    data = response.json()
    assert data["archived"] is True
    assert data["archived_at"] is not None


async def test_mark_tab_viewed_route_clears_unread(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    def fake_mark_tab_viewed(tab_id: str) -> bool:
        return True

    def fake_get_tab(tab_id: str) -> TerminalTab:
        return TerminalTab(
            id=tab_id,
            name="Viewed",
            shell=None,
            cwd=None,
            solo_mode=False,
            agent_type=AgentType.CLAUDE,
            target=ExecutionTarget.LOCAL,
            remote_profile_id=None,
            remote_cwd=None,
            remote_reconnect=True,
            port=12345,
            created_at=datetime.now(),
            is_active=False,
            workspace_id=None,
            workspace_name=None,
            workspace_role=None,
            archived=False,
            archived_at=None,
            last_viewed_at=datetime.now(),
            is_unread=False,
        )

    monkeypatch.setattr(
        "claude_hub.api.tabs.ttyd_manager.mark_tab_viewed",
        fake_mark_tab_viewed,
    )
    monkeypatch.setattr("claude_hub.api.tabs.ttyd_manager.get_tab", fake_get_tab)

    response = await client.post("/api/tabs/live-tab/view")

    assert response.status_code == 200
    data = response.json()
    assert data["is_unread"] is False
    assert data["last_viewed_at"] is not None


async def test_mark_tab_viewed_route_returns_404_for_missing_tab(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    def fake_mark_tab_viewed(tab_id: str) -> bool:
        return False

    monkeypatch.setattr(
        "claude_hub.api.tabs.ttyd_manager.mark_tab_viewed",
        fake_mark_tab_viewed,
    )

    response = await client.post("/api/tabs/missing-id/view")

    assert response.status_code == 404


def _make_route_tab(
    tab_id: str,
    *,
    archived: bool = False,
    parent_tab_id: str | None = None,
    subagent_id: str | None = None,
    workspace_id: str | None = None,
) -> TerminalTab:
    now = datetime.now()
    return TerminalTab(
        id=tab_id,
        name=tab_id,
        shell=None,
        cwd="/tmp/repo",
        solo_mode=False,
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        target=ExecutionTarget.LOCAL,
        remote_profile_id=None,
        remote_cwd=None,
        remote_reconnect=True,
        port=0,
        created_at=now,
        is_active=not archived,
        workspace_id=workspace_id,
        workspace_name="Repo" if workspace_id else None,
        workspace_role=None,
        parent_tab_id=parent_tab_id,
        subagent_id=subagent_id,
        archived=archived,
        archived_at=now if archived else None,
    )


async def test_list_tabs_archived_and_status_respect_include_subagents_filter(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    live_tabs = [
        _make_route_tab("manual-chat"),
        _make_route_tab("parent-linked-sub", parent_tab_id="manual-chat", subagent_id="sa-1"),
        _make_route_tab("blind-reviewer-sub", workspace_id="ws-1", subagent_id="sa-blind"),
    ]
    archived_tabs = [
        _make_route_tab("archived-manual", archived=True),
        _make_route_tab(
            "archived-sub",
            archived=True,
            parent_tab_id="manual-chat",
            subagent_id="sa-closed",
        ),
    ]
    now = datetime.now()
    statuses = [
        TerminalAgentStatus(
            tab_id=row.id,
            tab_name=row.name,
            agent_type=AgentType.CODEX,
            status=AgentRuntimeStatus.WORKING,
            status_text="Working",
            tmux_session=f"tmux-{row.id}",
            sampled_at=now,
        )
        for row in live_tabs
    ]

    async def fake_list_tab_agent_statuses() -> list[TerminalAgentStatus]:
        return list(statuses)

    monkeypatch.setattr("claude_hub.api.tabs.ttyd_manager.list_tabs", lambda: list(live_tabs))
    monkeypatch.setattr(
        "claude_hub.api.tabs.ttyd_manager.list_archived_tabs", lambda: list(archived_tabs)
    )
    monkeypatch.setattr(
        "claude_hub.api.tabs.ttyd_manager.list_tab_agent_statuses",
        fake_list_tab_agent_statuses,
    )
    monkeypatch.setattr(
        "claude_hub.api.tabs.ttyd_manager.get_tab",
        lambda tab_id: next((row for row in live_tabs if row.id == tab_id), None),
    )

    default_live = await client.get("/api/tabs")
    assert default_live.status_code == 200
    assert [row["id"] for row in default_live.json()] == [
        "manual-chat",
        "parent-linked-sub",
        "blind-reviewer-sub",
    ]

    filtered_live = await client.get("/api/tabs?include_subagents=false")
    assert filtered_live.status_code == 200
    assert [row["id"] for row in filtered_live.json()] == ["manual-chat"]

    default_archived = await client.get("/api/tabs/archived")
    assert default_archived.status_code == 200
    assert [row["id"] for row in default_archived.json()] == ["archived-manual", "archived-sub"]

    filtered_archived = await client.get("/api/tabs/archived?include_subagents=false")
    assert filtered_archived.status_code == 200
    assert [row["id"] for row in filtered_archived.json()] == ["archived-manual"]

    default_status = await client.get("/api/tabs/status")
    assert default_status.status_code == 200
    assert [row["tab_id"] for row in default_status.json()] == [
        "manual-chat",
        "parent-linked-sub",
        "blind-reviewer-sub",
    ]

    filtered_status = await client.get("/api/tabs/status?include_subagents=false")
    assert filtered_status.status_code == 200
    assert [row["tab_id"] for row in filtered_status.json()] == ["manual-chat"]


async def test_sidebar_pins_reject_and_drop_subagent_tabs(
    client: AsyncClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    store = ChatSidebarPreferencesStore(tmp_path)
    monkeypatch.setattr("claude_hub.api.tabs.chat_sidebar_preferences.get_store", lambda: store)
    live_tabs = [
        _sidebar_process("manual-chat"),
        _sidebar_process("unattributed-sub", subagent_id="sa-unattributed"),
        _sidebar_process("parent-only-sub", parent_tab_id="manual-chat"),
    ]
    _patch_sidebar_processes(monkeypatch, {tab.tab_id: tab for tab in live_tabs})

    rejected = await client.put(
        "/api/tabs/sidebar-preferences/pins/unattributed-sub",
        json={"pinned": True},
    )
    assert rejected.status_code == 404

    migrated = await client.post(
        "/api/tabs/sidebar-preferences/migrate-browser-pins",
        json={"pinned_tab_ids": ["manual-chat", "unattributed-sub", "parent-only-sub"]},
    )
    assert migrated.status_code == 200
    assert migrated.json() == {"pinned_tab_ids": ["manual-chat"]}


async def test_unarchive_tab_route_returns_409_for_managed_subagent(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    async def fake_unarchive_tab(tab_id: str) -> TerminalTab:
        raise ValueError(
            "Hub subagent tabs are managed by Claude Hub and cannot be restored as manual tabs"
        )

    monkeypatch.setattr("claude_hub.api.tabs.ttyd_manager.unarchive_tab", fake_unarchive_tab)

    response = await client.post("/api/tabs/subagent-tab/unarchive")
    assert response.status_code == 409
    assert "cannot be restored as manual tabs" in response.json()["detail"]


@pytest.mark.asyncio
async def test_bulk_archive_tabs_coalesces_state_save_and_preserves_order(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    from claude_hub.services.ttyd_manager import TTYDProcess

    manager = api_tabs_module.ttyd_manager
    monkeypatch.setattr(manager, "processes", {})
    monkeypatch.setattr(manager, "_tab_order", [])

    for idx in range(5):
        tid = f"manual-{idx}"
        proc = TTYDProcess(
            tab_id=tid,
            name=f"Chat {idx}",
            port=0,
            cwd="/tmp/repo",
            agent_type=AgentType.CODEX,
            session_kind=SessionKind.CHAT,
        )
        manager.processes[tid] = proc
        manager._tab_order.append(tid)

    already_archived = TTYDProcess(
        tab_id="already-archived",
        name="Archived",
        port=0,
        cwd="/tmp/repo",
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        archived=True,
    )
    manager.processes["already-archived"] = already_archived
    manager._tab_order.append("already-archived")

    subagent_proc = TTYDProcess(
        tab_id="subagent-1",
        name="Subagent",
        port=0,
        cwd="/tmp/repo",
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        subagent_id="sa-1",
    )
    manager.processes["subagent-1"] = subagent_proc
    manager._tab_order.append("subagent-1")

    save_calls = 0

    def _spy_save_state() -> None:
        nonlocal save_calls
        save_calls += 1

    monkeypatch.setattr(manager, "_save_state", _spy_save_state)

    response = await client.post(
        "/api/tabs/bulk-archive",
        json={
            "tab_ids": [
                "manual-0",
                "already-archived",
                "manual-1",
                "missing-tab",
                "subagent-1",
                "manual-2",
                "manual-3",
                "manual-4",
            ]
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["archived_ids"] == [f"manual-{i}" for i in range(5)]
    assert body["skipped_ids"] == ["already-archived", "missing-tab", "subagent-1"]
    assert save_calls == 1
    for i in range(5):
        assert manager.processes[f"manual-{i}"].archived is True


@pytest.mark.asyncio
async def test_fork_tab_route_forwards_request_id_for_idempotent_replay(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    """The client's idempotency key must reach the manager that dedupes it."""
    captured: list[tuple[str, int, str | None, str | None]] = []

    async def fake_fork_tab(
        tab_id: str,
        ordinal: int,
        turn_id: str | None = None,
        request_id: str | None = None,
    ) -> TerminalTab:
        captured.append((tab_id, ordinal, turn_id, request_id))
        return TerminalTab(
            id="fork-id",
            name="Source (fork)",
            shell="/bin/zsh",
            cwd="/tmp",
            agent_type=AgentType.CLAUDE,
            target=ExecutionTarget.LOCAL,
            remote_profile_id=None,
            remote_cwd=None,
            remote_reconnect=True,
            port=12346,
            created_at=datetime.now(),
            is_active=True,
            session_kind=SessionKind.CHAT,
            forked_from_tab_id=tab_id,
            forked_from_ordinal=ordinal,
        )

    monkeypatch.setattr("claude_hub.api.tabs.ttyd_manager.fork_tab", fake_fork_tab)

    response = await client.post(
        "/api/tabs/source-id/fork",
        json={"ordinal": 3, "turn_id": "turn-x", "request_id": "req-abc"},
    )

    assert response.status_code == 201
    assert captured == [("source-id", 3, "turn-x", "req-abc")]
    assert response.json()["forked_from_ordinal"] == 3


@pytest.mark.asyncio
async def test_fork_tab_route_accepts_a_body_without_request_id(
    client: AsyncClient, monkeypatch: MonkeyPatch
) -> None:
    """A legacy client keeps forking; the key is optional, not required."""
    captured: list[str | None] = []

    async def fake_fork_tab(
        tab_id: str,
        ordinal: int,
        turn_id: str | None = None,
        request_id: str | None = None,
    ) -> TerminalTab:
        captured.append(request_id)
        return TerminalTab(
            id="fork-id",
            name="Source (fork)",
            shell="/bin/zsh",
            cwd="/tmp",
            agent_type=AgentType.CLAUDE,
            target=ExecutionTarget.LOCAL,
            remote_profile_id=None,
            remote_cwd=None,
            remote_reconnect=True,
            port=12347,
            created_at=datetime.now(),
            is_active=True,
            session_kind=SessionKind.CHAT,
        )

    monkeypatch.setattr("claude_hub.api.tabs.ttyd_manager.fork_tab", fake_fork_tab)

    response = await client.post("/api/tabs/source-id/fork", json={"ordinal": 0})

    assert response.status_code == 201
    assert captured == [None]
