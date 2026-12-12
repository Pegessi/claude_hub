"""Exercise the same persisted links from the Chat, Workspace and turn entry points."""

import importlib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from httpx import AsyncClient

from claude_hub import services
from claude_hub.api import tabs
from claude_hub.models import (
    AgentStreamEventType,
    ExecutionTarget,
    SessionKind,
    Workspace,
    WorkspaceSessionRole,
)
from claude_hub.models.schema_domains.terminal import ChatLinkPreference
from claude_hub.services.agent_stream.store import AgentStreamStore
from claude_hub.services.chat_links import ChatLinks, project_peers
from claude_hub.services.ttyd_manager import TTYDManager, TTYDProcess
from claude_hub.services.workspace_manager.workspaces.prompts import build_resident_agent_prompt
from tests.test_agent_stream_retirement import turn_event

TM = importlib.import_module("claude_hub.services.ttyd_manager")
pytestmark = pytest.mark.asyncio


def workspace(name: str, path: Path) -> Workspace:
    return Workspace(
        id=name,
        name=name,
        path=str(path),
        default_branch="main",
        session_prefix=name,
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )


def add_chat(manager: TTYDManager, name: str, cwd: Path) -> TTYDProcess:
    tab = TTYDProcess(
        name, 23001 + len(manager.processes), name, cwd=str(cwd), session_kind=SessionKind.CHAT
    )
    manager.processes[name] = tab
    return tab


@pytest.fixture
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TTYDManager:
    wm = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm, "STATE_ROOT", tmp_path / "streams")
    monkeypatch.setattr(TM, "STATE_FILE", tmp_path / "tabs.json")
    monkeypatch.setattr(TM, "ORDER_FILE", tmp_path / "order.json")
    manager = TTYDManager()
    monkeypatch.setattr(tabs, "ttyd_manager", manager)
    monkeypatch.setattr(services, "ttyd_manager", manager)
    items = {
        "evo": workspace("evo", tmp_path),
        "other": workspace("other", tmp_path / "other"),
        "remote": workspace("remote", tmp_path),
    }
    items["remote"].target = ExecutionTarget.REMOTE
    monkeypatch.setattr(tabs.workspace_manager, "workspaces", items)
    add_chat(manager, "a", tmp_path)
    add_chat(manager, "b", tmp_path)
    return manager


async def test_link_round_trip_retains_direct_identity(
    hub: TTYDManager, client: AsyncClient, tmp_path: Path
) -> None:
    chat = hub.processes["a"]
    chat.env["NOT_PUBLIC"] = "sensitive-test-marker"
    before = chat.to_schema()
    response = await client.get("/api/tabs/chat-links")
    assert response.status_code == 200
    assert "sensitive-test-marker" not in response.text
    assert response.json()[0] == dict(tab_id="a", mode="auto", workspace_id="evo", project=None)
    url = "/api/tabs/a/chat-link"
    choice = dict(mode="manual", workspace_id="other", project="  长文   VLM-1M ")
    saved = await client.put(url, json=choice)
    assert saved.json() == dict(
        tab_id="a", mode="manual", workspace_id="other", project="长文 VLM-1M"
    )
    assert hub.get_tab("a") == before
    assert TTYDManager().processes["a"].chat_link.project == "长文 VLM-1M"
    del tabs.workspace_manager.workspaces["other"]
    assert (await client.get("/api/tabs/chat-links")).json()[0]["workspace_id"] is None
    disabled = await client.put(url, json={"mode": "off"})
    assert disabled.json()["workspace_id"] is None
    assert TTYDManager().processes["a"].chat_link.mode == "off"
    assert (await client.put(url, json={"mode": "auto"})).json()["workspace_id"] == "evo"
    tabs.workspace_manager.workspaces["dup"] = workspace("dup", tmp_path)
    assert (await client.get("/api/tabs/chat-links")).json()[0]["workspace_id"] is None


async def test_unsupported_and_private_conversations(
    hub: TTYDManager, client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.api import feishu_bot
    from claude_hub.services.dot import get_dot_service

    monkeypatch.setattr(get_dot_service(), "_peek_state", lambda: {"tab_id": "a"})
    external = SimpleNamespace(bindings=[SimpleNamespace(tab_id="b")])
    monkeypatch.setattr(feishu_bot._pool, "snapshot", lambda **kw: SimpleNamespace(bots=[external]))
    managed = add_chat(hub, "managed", tmp_path)
    managed.workspace_role = WorkspaceSessionRole.ORCHESTRATOR
    managed.workspace_id = "evo"
    managed.managed_session_id = "session"
    add_chat(hub, "term", tmp_path).session_kind = SessionKind.TERMINAL
    add_chat(hub, "archive", tmp_path).archived = True
    add_chat(hub, "agent", tmp_path).parent_tab_id = "a"
    assert (await client.get("/api/tabs/chat-links")).json() == [
        dict(tab_id="managed", mode="managed", workspace_id="evo", project=None)
    ]
    for name in ("a", "b", "term", "archive", "agent", "managed", "missing"):
        result = await client.put(f"/api/tabs/{name}/chat-link", json={"mode": "off"})
        assert result.status_code == (409 if name == "managed" else 404)
        assert project_peers(name, "130B") is None


async def test_reject_invalid_preferences_and_rollback_failed_write(
    hub: TTYDManager, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "/api/tabs/a/chat-link"
    for body in (
        {"mode": "manual"},
        {"mode": "manual", "workspace_id": "evo", "project": "bad\nname"},
        {"mode": "manual", "workspace_id": "evo", "project": "x" * 65},
        {"mode": "auto", "workspace_id": "evo", "project": "injected"},
        {"mode": "off", "project": "omni"},
        {"mode": "managed"},
    ):
        assert (await client.put(url, json=body)).status_code == 422
    for identity in ("remote", "gone"):
        body = {"mode": "manual", "workspace_id": identity}
        assert (await client.put(url, json=body)).status_code == 404
    monkeypatch.setattr(hub, "_persist_state", Mock(side_effect=OSError("disk full")))
    assert (await client.put(url, json={"mode": "off"})).status_code == 503
    assert hub.processes["a"].chat_link.mode == "auto"


async def test_project_handoff_scope_and_child_inheritance(
    hub: TTYDManager, tmp_path: Path, client: AsyncClient
) -> None:
    for name, ws, project in (("a", "evo", "130B"), ("c", "evo", "Omni"), ("d", "other", "130B")):
        if name not in hub.processes:
            add_chat(hub, name, tmp_path)
        body = dict(mode="manual", workspace_id=ws, project=project)
        assert (await client.put(f"/api/tabs/{name}/chat-link", json=body)).status_code == 200
    assert project_peers("b", "130B + Omni") is None
    assert project_peers("b", "1130b") is None
    assert project_peers("b", "continue") is None
    assert project_peers("b", "继续优化130b性能") == ("evo", "130B", [hub.get_tab("a")])
    assert project_peers("b", "next") == ("evo", "130B", [hub.get_tab("a")])
    assert TTYDManager().processes["b"].chat_link.project == "130B"
    child = add_chat(hub, "child", tmp_path / "other")
    child.parent_tab_id, child.subagent_id = "b", "agent"
    assert project_peers("child", "Omni") == ("evo", "130B", [hub.get_tab("a")])
    assert project_peers("a", "Omni") == ("evo", "130B", [])
    hub.processes["b"].cwd = str(tmp_path / "other")
    assert project_peers("b", "next") is None
    assert project_peers("child", "Omni") is None
    hub.set_chat_link("b", ChatLinkPreference(mode="off"))
    assert project_peers("b", "130b") is None
    child.parent_tab_id = "child"
    assert project_peers("child", "130b") is None


async def test_archived_explicit_source_and_chat_reference(
    hub: TTYDManager, tmp_path: Path
) -> None:
    source_id = "9b11e06d-8138-4737-a73d-755215050137"
    source = add_chat(hub, source_id, tmp_path)
    source.chat_link = ChatLinkPreference(mode="manual", workspace_id="evo", project="Omni")
    source.archived = True
    inferred = add_chat(hub, "inferred", tmp_path)
    inferred.name = "Omni tuning"
    links = ChatLinks(hub, tabs.workspace_manager.workspaces)
    assert links.resolve(inferred).project == "Omni"
    assert links.peers("b", f"https://hub/?tab={source_id}") == (
        "evo",
        "Omni",
        [source.to_schema()],
    )
    assert all(link.tab_id != source_id for link in links.active())
    assert links.peers(source_id, "") is None


async def test_resident_activity_uses_only_shared_reply_not_raw_transcript(
    hub: TTYDManager, client: AsyncClient
) -> None:
    hub.set_chat_link("a", ChatLinkPreference(mode="manual", workspace_id="evo", project="Omni"))
    hub.processes["b"].name = "Omni"
    for tab_id, reply in (("a", "Video VAU done"), ("b", "private unconfirmed result")):
        store = AgentStreamStore("terminal-tabs", f"terminal-tab-{tab_id}")
        start = turn_event(store.session_id, tab_id)
        await store.append(start)
        await store.append(
            start.model_copy(
                update={
                    "type": AgentStreamEventType.TURN_COMPLETED,
                    "payload": {"assistant_text": reply},
                }
            )
        )
    api = "/api/tabs/project-activity?workspace_id="
    result = await client.get(api + "evo")
    assert result.status_code == 200
    assert "private" not in result.text
    assert [(item["project"], item["tab_id"], item["excerpt"]) for item in result.json()] == [
        ("Omni", "a", "Video VAU done")
    ]
    assert (await client.get(api + "other")).json() == []
    assert (await client.get(api + "remote")).status_code == 404
    ws = tabs.workspace_manager.workspaces["evo"]
    assert api + "evo" in build_resident_agent_prompt(ws, "http://localhost:9999", "s")
    ws.resident_agent_master_mode = True
    assert api not in build_resident_agent_prompt(ws, "http://localhost:9999", "s")
    ws.resident_agent_master_mode = False
    ws.resident_agent_target = ExecutionTarget.REMOTE
    assert api not in build_resident_agent_prompt(ws, "http://localhost:9999", "s")
    hub.set_chat_link("a", ChatLinkPreference(mode="off"))
    assert (await client.get(api + "evo")).json() == []
