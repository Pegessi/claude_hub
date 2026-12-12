"""Exercise the same persisted links from the Chat, Workspace and turn entry points."""

import asyncio
import importlib
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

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


async def test_create_linked_chat_and_duplicate_keep_direct_identity(
    hub: TTYDManager, client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(TTYDProcess, "ensure_tmux_session", AsyncMock(return_value=False))
    monkeypatch.setattr(TTYDProcess, "start", AsyncMock())
    link = dict(mode="manual", workspace_id="evo", project="130B")
    body = dict(name="130B · New Chat", cwd=str(tmp_path), session_kind="chat", chat_link=link)
    for invalid, status in (
        (dict(session_kind="terminal"), 422),
        (dict(target="remote"), 422),
        (dict(chat_link={"mode": "auto"}), 422),
        (dict(chat_link=dict(link, workspace_id="remote")), 404),
    ):
        assert (await client.post("/api/tabs", json=body | invalid)).status_code == status
    assert set(hub.processes) == {"a", "b"}
    created = await client.post("/api/tabs", json=body)
    assert created.status_code == 201
    clone = await client.post(f"/api/tabs/{created.json()['id']}/duplicate")
    assert clone.status_code == 201
    assert clone.json()["id"] != created.json()["id"]
    restored = TTYDManager()
    for item in (created.json(), clone.json()):
        assert item["workspace_id"] is None
        assert item["project_link"] == dict(link, tab_id=item["id"], workspace_name="evo")
        assert restored.processes[item["id"]].chat_link.model_dump() == link


async def test_link_round_trip_retains_direct_identity(
    hub: TTYDManager, client: AsyncClient, tmp_path: Path
) -> None:
    chat = hub.processes["a"]
    chat.env["NOT_PUBLIC"] = "sensitive-test-marker"
    before = chat.to_schema()
    response = await client.get("/api/tabs/chat-projects")
    assert response.status_code == 200
    assert "sensitive-test-marker" not in response.text
    assert [ws["workspace_id"] for ws in response.json()] == ["evo", "other"]
    assert (await client.get("/api/tabs")).json()[0]["project_link"] == dict(
        tab_id="a", mode="auto", workspace_id="evo", workspace_name="evo", project=None
    )
    url = "/api/tabs/a/chat-link"
    choice = dict(mode="manual", workspace_id="other", project="  长文   VLM-1M ")
    saved = await client.put(url, json=choice)
    assert saved.json() == dict(
        tab_id="a",
        mode="manual",
        workspace_id="other",
        workspace_name="other",
        project="长文 VLM-1M",
    )
    assert (await client.get("/api/tabs/chat-projects")).json()[1]["projects"] == ["长文 VLM-1M"]
    assert hub.get_tab("a") == before
    assert TTYDManager().processes["a"].chat_link.project == "长文 VLM-1M"
    del tabs.workspace_manager.workspaces["other"]
    assert (await client.get("/api/tabs")).json()[0]["project_link"]["workspace_id"] is None
    disabled = await client.put(url, json={"mode": "off"})
    assert disabled.json()["workspace_id"] is None
    assert TTYDManager().processes["a"].chat_link.mode == "off"
    assert (await client.put(url, json={"mode": "auto"})).json()["workspace_id"] == "evo"
    tabs.workspace_manager.workspaces["dup"] = workspace("dup", tmp_path)
    assert (await client.get("/api/tabs")).json()[0]["project_link"]["workspace_id"] is None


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
    listed = (await client.get("/api/tabs")).json()
    assert [row["project_link"] for row in listed if row["project_link"]] == [
        dict(
            tab_id="managed", mode="managed", workspace_id="evo", workspace_name=None, project=None
        )
    ]
    for name in ("a", "b", "term", "archive", "agent", "managed", "missing"):
        result = await client.put(f"/api/tabs/{name}/chat-link", json={"mode": "off"})
        assert result.status_code == (409 if name == "managed" else 404)
        assert await project_peers(name, "130B") is None
    # A partial ownership record is still outside the ordinary sidebar.
    managed.workspace_role = None
    managed.managed_session_id = None
    assert (
        await client.put("/api/tabs/managed/chat-link", json={"mode": "off"})
    ).status_code == 409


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
    assert await project_peers("b", "130B + Omni") is None
    assert await project_peers("b", "1130b") is None
    assert await project_peers("b", "continue") is None
    assert await project_peers("b", "继续优化130b性能") == ("evo", "130B", [("130B", "a", "a")])
    assert await project_peers("b", "next") == ("evo", "130B", [("130B", "a", "a")])
    assert TTYDManager().processes["b"].chat_link.project == "130B"
    child = add_chat(hub, "child", tmp_path / "other")
    child.parent_tab_id, child.subagent_id = "b", "agent"
    child.workspace_id = "other"  # Display-only attribution from SubagentService.
    assert await project_peers("child", "Omni") == ("evo", "130B", [("130B", "a", "a")])
    assert await project_peers("a", "Omni") == ("evo", "130B", [])
    hub.processes["b"].cwd = str(tmp_path / "other")
    assert await project_peers("b", "next") is None
    assert await project_peers("child", "Omni") is None
    hub.set_chat_link("b", ChatLinkPreference(mode="off"))
    assert await project_peers("b", "130b") is None
    child.parent_tab_id = "child"
    assert await project_peers("child", "130b") is None


async def test_archived_explicit_source_and_chat_reference(
    hub: TTYDManager, tmp_path: Path, client: AsyncClient
) -> None:
    source_id = "9b11e06d-8138-4737-a73d-755215050137"
    source = add_chat(hub, source_id, tmp_path)
    source.chat_link = ChatLinkPreference(mode="manual", workspace_id="evo", project="Omni")
    source.archived = True
    inferred = add_chat(hub, "inferred", tmp_path)
    inferred.name = "Omni tuning"
    links = await ChatLinks.current()
    assert links.resolve(inferred).project == "Omni"
    assert links.peers("b", f"https://hub/?tab={source_id}") == (
        "evo",
        "Omni",
        [("Omni", source_id, source_id)],
    )
    assert links.peers(source_id, "") is None
    assert (await client.get("/api/tabs/archived")).json()[0]["project_link"]["project"] == "Omni"
    url = f"/api/tabs/{source_id}/chat-link"
    assert (await client.put(url, json={"mode": "auto"})).status_code == 404
    assert (await client.put(url, json={"mode": "off"})).status_code == 200
    assert source.archived and TTYDManager().processes[source_id].chat_link.mode == "off"
    assert await project_peers("b", "Omni") is None


async def test_exact_root_matches_lexical_cwd_variants_only(
    hub: TTYDManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    chat = hub.processes["b"]
    links = await ChatLinks.current()
    chat.cwd = "~/other/../"
    assert links.resolve(chat).workspace_id == "evo"
    chat.cwd = "~/other"
    assert links.resolve(chat).workspace_id == "other"
    chat.cwd = "~/other/child"
    assert links.resolve(chat).workspace_id is None


@pytest.mark.parametrize("mode", ["auto", "off", "moved", "ambiguous", "valid"])
async def test_reference_uses_current_assignment_not_raw_hint(
    hub: TTYDManager, tmp_path: Path, mode: str
) -> None:
    from claude_hub.services.chat_links import project_context

    hub.set_chat_link("a", ChatLinkPreference(mode="manual", workspace_id="evo", project="Omni"))
    source = add_chat(hub, "9b11e06d-8138-4737-a73d-755215050137", tmp_path)
    ref = f"https://hub/?tab={source.tab_id}"
    if mode in ("auto", "off"):
        if mode == "off":
            source.chat_link = ChatLinkPreference(mode="off")
        assert '"project": "Omni"' in await project_context("b", f"Omni {ref}")
        return

    source.chat_link = ChatLinkPreference(mode="auto", workspace_id="evo", project="Omni")
    if mode == "valid":
        assert '"project": "Omni"' in await project_context("b", ref)
        return
    source.cwd = str(tmp_path / "other")
    if mode == "ambiguous":
        tabs.workspace_manager.workspaces["dup"] = workspace("dup", tmp_path / "other")
    assert await project_context("b", ref) == ""
    assert hub.processes["b"].chat_link.project is None
    # A different current Workspace vetoes the match; no unique root is just unlinked.
    assert bool(await project_context("b", f"Omni {ref}")) == (mode == "ambiguous")


async def test_binding_lookup_off_loop_and_not_needed_without_local_chats(
    hub: TTYDManager, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.api import feishu_bot
    from claude_hub.services.chat_links import project_context

    loop_thread = threading.get_ident()
    threads = []

    def snapshot(*, sync_environment: bool) -> SimpleNamespace:
        assert not sync_environment
        threads.append(threading.get_ident())
        return SimpleNamespace(bots=[])

    monkeypatch.setattr(feishu_bot._pool, "snapshot", snapshot)
    hub.set_chat_link("a", ChatLinkPreference(mode="manual", workspace_id="evo", project="Omni"))
    assert (await client.get("/api/tabs")).json()[0]["project_link"]["project"] == "Omni"
    assert await project_context("b", "Omni")
    assert threads and loop_thread not in threads
    threads.clear()
    with monkeypatch.context() as empty:
        empty.setattr(tabs.workspace_manager, "workspaces", {})
        assert (await client.get("/api/tabs")).status_code == 200
    hub.processes.clear()
    assert (await client.get("/api/tabs/chat-projects")).status_code == 200
    assert not threads


async def test_activity_batches_streams_and_uses_one_project_spelling(
    hub: TTYDManager, tmp_path: Path, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services.agent_stream import store
    from claude_hub.services.chat_links import project_context

    for i in range(32):
        tab_id = f"source-{i}"
        add_chat(hub, tab_id, tmp_path).chat_link = ChatLinkPreference(
            mode="manual", workspace_id="evo", project="Omni" if i == 0 else "omni"
        )
        stream = AgentStreamStore("terminal-tabs", f"terminal-tab-{tab_id}")
        event = turn_event(stream.session_id, tab_id)
        await stream.append(event)
        await stream.append(
            event.model_copy(
                update={
                    "type": AgentStreamEventType.TURN_COMPLETED,
                    "payload": {"assistant_text": tab_id},
                }
            )
        )
    connections = Mock(wraps=store.connection)
    monkeypatch.setattr(store, "connection", connections)
    rows = (await client.get("/api/tabs/project-activity?workspace_id=evo")).json()
    assert connections.call_count == 1
    assert len(rows) == 12
    assert all(row["project"] == "Omni" and row["excerpt"] == row["tab_id"] for row in rows)
    connections.reset_mock()
    context = await project_context("b", "omni")
    assert connections.call_count == 1
    assert context.count('"excerpt"') == 4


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


async def test_unlink_during_stream_read_discards_handoff(
    hub: TTYDManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.services import chat_links

    hub.set_chat_link("a", ChatLinkPreference(mode="manual", workspace_id="evo", project="130B"))
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def read(sources: list[tuple[str, str, str]]) -> list[chat_links.ProjectActivity]:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(3)
        return [
            chat_links.ProjectActivity(
                project="130B", tab_id="a", title="a", written_at=datetime.now(), excerpt="stale"
            )
        ]

    monkeypatch.setattr(chat_links, "read_project_activity", read)
    pending = asyncio.create_task(chat_links.project_context("b", "130B"))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        hub.set_chat_link("a", ChatLinkPreference(mode="off"))
    finally:
        release.set()
    assert await pending == ""


async def test_project_link_to_real_provider_prompt(
    hub: TTYDManager, client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.api import agent_stream
    from claude_hub.services.agent_stream.native import (
        ClaudeNativeSession,
        strip_hub_runtime_guidance,
    )

    monkeypatch.setattr(agent_stream, "ttyd_manager", hub)
    for project, reply in (("130B", "candidate-v2064"), ("Omni", "unrelated-v341")):
        add_chat(hub, project, tmp_path)
        response = await client.put(
            f"/api/tabs/{project}/chat-link",
            json={"mode": "manual", "workspace_id": "evo", "project": project},
        )
        assert response.status_code == 200
        store = AgentStreamStore("terminal-tabs", f"terminal-tab-{project}")
        event = turn_event(store.session_id, project)
        await store.append(event)
        await store.append(
            event.model_copy(
                update={
                    "type": AgentStreamEventType.TEXT_DELTA,
                    "payload": {"text": reply},
                }
            )
        )
        await store.append(
            event.model_copy(
                update={
                    "type": AgentStreamEventType.TURN_COMPLETED,
                    "payload": {"assistant_text": reply},
                }
            )
        )
    session = agent_stream._terminal_tab_stream_session("b")
    assert session is not None
    provider = ClaudeNativeSession(session)
    message = "继续优化130B"
    with monkeypatch.context() as remote:
        remote.setattr(provider, "_base", "https://remote.example.test", raising=False)
        assert await provider._prepare_turn_context(message) == ""
        assert hub.processes["b"].chat_link.project is None
    prompt, _ = await provider._with_first_turn_prefixes(message)
    assert "candidate-v2064" in prompt
    assert "unrelated-v341" not in prompt
    assert "private old turn" not in prompt
    assert strip_hub_runtime_guidance(prompt) == message
    assert hub.processes["b"].workspace_id is None
    assert hub.processes["b"].chat_link.project == "130B"
    # Unacknowledged sends retry. Acknowledged, unchanged context is not replayed.
    again, _ = await provider._with_first_turn_prefixes("retry")
    assert "candidate-v2064" in again
    await provider._on_turn_sent()
    assert await provider._with_first_turn_prefixes("next") == ("next", False)
    hub.set_chat_link("b", ChatLinkPreference(mode="manual", workspace_id="evo", project="Omni"))
    provider._begin_turn()
    switched, _ = await provider._with_first_turn_prefixes("next")
    assert "unrelated-v341" in switched and "candidate-v2064" not in switched
    await provider._on_turn_sent()
    provider._finalize_cancelled_turn_retention(False)
    provider._end_turn()
    retry, _ = await provider._with_first_turn_prefixes("retry")
    assert "unrelated-v341" in retry


async def test_maso_banner_only_on_first_guidance(
    hub: TTYDManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.api import agent_stream
    from claude_hub.services import chat_links
    from claude_hub.services.agent_stream.maso_http import MasoHttpSession

    monkeypatch.setattr(agent_stream, "ttyd_manager", hub)
    monkeypatch.setattr(chat_links, "project_context", AsyncMock(side_effect=["first", "update"]))
    session = agent_stream._terminal_tab_stream_session("b")
    assert session is not None
    session.env["MASO_BASE_URL"] = "http://127.0.0.1:9999"
    provider = MasoHttpSession(session)
    first, _ = await provider._with_first_turn_prefixes("one")
    assert first.startswith("MASO HTTP transport:")
    await provider._on_turn_sent()
    second, _ = await provider._with_first_turn_prefixes("two")
    assert "update" in second and "MASO HTTP transport:" not in second
