"""Hub subagent service and API contracts with a faked Chat runtime (no providers)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx
import pytest
from fastapi import FastAPI

from claude_hub.api import subagents as subagents_api
from claude_hub.auth.dependencies import get_current_user
from claude_hub.models import AgentType, SessionKind, TerminalTab, User
from claude_hub.services import subagents as subagents_service
from claude_hub.services.local_storage import read_document, write_document
from claude_hub.services.subagents import (
    SUBAGENT_PREAMBLE,
    SubagentInteractionRequired,
    SubagentRuntime,
    SubagentService,
)
from claude_hub.services.terminal_runtime.retirement_listeners import notify_tab_retired

Behavior = Callable[[str, str, str, float], Awaitable[str]]


class FakeChats:
    """Stands in for ttyd_manager + dispatch_tab_chat_and_wait."""

    def __init__(self) -> None:
        self.tabs: Dict[str, TerminalTab] = {}
        self.create_calls: List[Dict[str, Any]] = []
        self.sent: List[Dict[str, Any]] = []
        self.cancelled_turns: List[str] = []
        self.behavior: Behavior = self.answer
        self.counter = 0
        self.create_delay = 0.0
        # Test seam for SubagentRuntime.resolve_workspace: (parent, cwd) -> (id, name).
        self.resolve_workspace: Optional[Callable[[Optional[TerminalTab], str], Any]] = None

    def add_tab(
        self, tab_id: str, *, cwd: str, archived: bool = False, **extra: Any
    ) -> TerminalTab:
        agent_type = extra.pop("agent_type", AgentType.CLAUDE)
        session_kind = extra.pop(
            "session_kind",
            SessionKind.TERMINAL if agent_type == AgentType.TERMINAL else SessionKind.CHAT,
        )
        tab = TerminalTab(
            id=tab_id,
            name=tab_id,
            cwd=cwd,
            port=0,
            created_at=datetime.now(timezone.utc),
            is_active=True,
            agent_type=agent_type,
            session_kind=session_kind,
            archived=archived,
            **extra,
        )
        self.tabs[tab_id] = tab
        return tab

    async def create_tab(self, **kwargs: Any) -> TerminalTab:
        self.create_calls.append(kwargs)
        self.counter += 1
        tab_id = f"sub-tab-{self.counter}"
        if self.create_delay:
            await asyncio.sleep(self.create_delay)
        return self.add_tab(
            tab_id,
            cwd=kwargs["cwd"],
            solo_mode=kwargs["solo_mode"],
            parent_tab_id=kwargs.get("parent_tab_id"),
            subagent_id=kwargs.get("subagent_id"),
            workspace_id=kwargs.get("workspace_id"),
            workspace_name=kwargs.get("workspace_name"),
        )

    async def archive_tab(self, tab_id: str) -> None:
        tab = self.tabs[tab_id]
        self.tabs[tab_id] = tab.model_copy(update={"archived": True})
        notify_tab_retired(tab_id)  # the real manager notifies after persisting

    def delete_tab(self, tab_id: str) -> None:
        self.tabs.pop(tab_id)
        notify_tab_retired(tab_id)

    async def run_turn(
        self,
        tab_id: str,
        text: str,
        turn_id: str,
        visible: str,
        timeout: float,
        *,
        deadline_controller: Any = None,
    ) -> str:
        self.sent.append(
            {
                "tab_id": tab_id,
                "text": text,
                "turn_id": turn_id,
                "visible": visible,
                "deadline_controller": deadline_controller,
            }
        )
        try:
            return await asyncio.wait_for(self.behavior(tab_id, text, turn_id, timeout), timeout)
        except asyncio.TimeoutError:
            self.cancelled_turns.append(turn_id)
            raise TimeoutError("did not complete") from None
        except asyncio.CancelledError:
            self.cancelled_turns.append(turn_id)
            raise

    @staticmethod
    async def answer(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await asyncio.sleep(0)
        return "ANSWER: " + text.rsplit("\n", 1)[-1]

    def runtime(self) -> SubagentRuntime:
        def resolve_env(preset: Optional[str], env: Dict[str, str]) -> Dict[str, str]:
            if preset == "bad":
                raise ValueError("Unknown env preset 'bad'")
            return {**({"PRESET": preset} if preset else {}), **env}

        return SubagentRuntime(
            create_tab=self.create_tab,
            run_turn=self.run_turn,
            archive_tab=self.archive_tab,
            get_tab=self.tabs.get,
            list_tabs=lambda: list(self.tabs.values()),
            resolve_env=resolve_env,
            resolve_workspace=self.resolve_workspace or (lambda parent, cwd: None),
        )


@pytest.fixture
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    chats = FakeChats()
    chats.add_tab("parent", cwd=str(tmp_path), solo_mode=True)
    service = SubagentService(
        tmp_path / "subagents.json",
        chats.runtime(),
        archive_grace_seconds=0,
        timeout_retention_seconds=0,
    )
    await service.start()
    monkeypatch.setattr(subagents_service, "_service", service)
    app = FastAPI()
    app.include_router(subagents_api.router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="local", name="Local", email="local@example.test"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield chats, service, client, tmp_path
    await service.stop()


def _body(tmp_path: Path, **extra: Any) -> Dict[str, Any]:
    return {
        "agent_type": "codex",
        "prompt": "summarize X",
        "parent_tab_id": "parent",
        **extra,
    }


async def _wait(client: httpx.AsyncClient, result: Dict[str, Any]) -> Dict[str, Any]:
    response = await client.get(
        f"/api/subagents/{result['subagent_id']}/turns/{result['turn_id']}",
        params={"wait": 5},
    )
    assert response.status_code == 200, response.text
    data: Dict[str, Any] = response.json()
    return data


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def _eventually(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    """State saves run in a thread, so post-turn effects need real time."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


async def test_blocking_result_returns_final_answer_and_archives(env) -> None:
    chats, service, client, tmp_path = env
    created = await client.post(
        "/api/subagents", json=_body(tmp_path, model="gpt-x", effort="high")
    )
    assert created.status_code == 201, created.text
    started = created.json()
    assert started["status"] == "running"
    result = await _wait(client, started)
    assert result["status"] == "completed"
    assert result["final_text"] == "ANSWER: summarize X"
    call = chats.create_calls[0]
    assert call["session_kind"] == SessionKind.CHAT
    assert call["agent_type"] == AgentType.CODEX
    assert call["cwd"] == str(tmp_path)  # parent's cwd by default
    assert call["parent_tab_id"] == "parent"
    assert call["solo_mode"] is True  # inherited from the parent Chat
    assert call["env"] == {
        "CODEX_MODEL": "gpt-x",
        "CODEX_REASONING_EFFORT": "high",
        "CLAUDE_HUB_SUBAGENT_ID": started["subagent_id"],
    }
    # No bootstrap turn: one turn whose provider text carries a short preamble,
    # while the visible Chat text is the caller's prompt.
    assert len(chats.sent) == 1
    assert SUBAGENT_PREAMBLE in chats.sent[0]["text"]
    assert chats.sent[0]["visible"] == "summarize X"
    assert chats.sent[0]["turn_id"] == started["turn_id"]
    record = service.get(started["subagent_id"])
    await _eventually(lambda: record.closed)
    assert record.close_reason == "turn completed"
    assert chats.tabs[started["tab_id"]].archived is True
    # The record survives on disk for later `agent result` calls.
    stored = read_document((tmp_path / "subagents.json"))
    turn = stored["subagents"][started["subagent_id"]]["turns"][0]
    assert turn["status"] == "completed" and turn["final_text"] == "ANSWER: summarize X"


async def test_background_polling_and_latest_turn(env) -> None:
    chats, service, client, tmp_path = env
    gate = asyncio.Event()

    async def slow(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await gate.wait()
        return "done later"

    chats.behavior = slow
    started = (await client.post("/api/subagents", json=_body(tmp_path))).json()
    pending = await client.get(
        f"/api/subagents/{started['subagent_id']}/turns/latest", params={"wait": 0.05}
    )
    assert pending.json()["status"] == "running"
    gate.set()
    result = await _wait(client, started)
    assert result["status"] == "completed" and result["final_text"] == "done later"


async def test_same_call_id_is_idempotent(env) -> None:
    chats, service, client, tmp_path = env
    body = _body(tmp_path, call_id="call-1")
    first, second = await asyncio.gather(
        client.post("/api/subagents", json=body),
        client.post("/api/subagents", json=body),
    )
    assert first.status_code == second.status_code == 201
    assert first.json()["subagent_id"] == second.json()["subagent_id"]
    assert first.json()["turn_id"] == second.json()["turn_id"]
    await _wait(client, first.json())
    replay = await client.post("/api/subagents", json=body)
    assert replay.json()["turn_id"] == first.json()["turn_id"]
    assert replay.json()["status"] == "completed"
    assert len(chats.create_calls) == 1 and len(chats.sent) == 1
    conflict = await client.post("/api/subagents", json={**body, "prompt": "other"})
    assert conflict.status_code == 409


async def test_kept_subagent_follow_up_and_close(env) -> None:
    chats, service, client, tmp_path = env
    started = (await client.post("/api/subagents", json=_body(tmp_path, keep=True))).json()
    assert (await _wait(client, started))["status"] == "completed"
    await _settle()
    assert service.get(started["subagent_id"]).closed is False
    url = f"/api/subagents/{started['subagent_id']}/turns"
    follow = await client.post(url, json={"prompt": "and Y?", "call_id": "f-1"})
    assert follow.status_code == 201, follow.text
    again = await client.post(url, json={"prompt": "and Y?", "call_id": "f-1"})
    assert again.json()["turn_id"] == follow.json()["turn_id"]
    result = await _wait(client, follow.json())
    assert result["final_text"] == "ANSWER: and Y?"
    # Same conversation tab, and follow-ups carry no preamble.
    assert [s["tab_id"] for s in chats.sent] == [started["tab_id"]] * 2
    assert chats.sent[1]["text"] == "and Y?"
    listed = (await client.get("/api/subagents", params={"parent_tab_id": "parent"})).json()
    assert [row["id"] for row in listed] == [started["subagent_id"]]
    assert listed[0]["turn_count"] == 2
    closed = await client.post(f"/api/subagents/{started['subagent_id']}/close")
    assert closed.json()["closed"] is True
    assert chats.tabs[started["tab_id"]].archived is True
    refused = await client.post(url, json={"prompt": "more"})
    assert refused.status_code == 409


async def test_follow_up_requires_keep(env) -> None:
    chats, service, client, tmp_path = env
    started = (await client.post("/api/subagents", json=_body(tmp_path))).json()
    await _wait(client, started)
    response = await client.post(
        f"/api/subagents/{started['subagent_id']}/turns", json={"prompt": "again"}
    )
    assert response.status_code == 409


async def test_timeout_cancels_turn(env) -> None:
    chats, service, client, tmp_path = env

    async def never(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await asyncio.Event().wait()
        return ""

    chats.behavior = never
    started = (
        await client.post("/api/subagents", json=_body(tmp_path, timeout_seconds=0.05))
    ).json()
    result = await _wait(client, started)
    assert result["status"] == "timeout"
    assert started["turn_id"] in chats.cancelled_turns
    await _eventually(lambda: chats.tabs[started["tab_id"]].archived)


async def test_cancel_running_turn(env) -> None:
    chats, service, client, tmp_path = env

    async def never(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await asyncio.Event().wait()
        return ""

    chats.behavior = never
    started = (await client.post("/api/subagents", json=_body(tmp_path, keep=True))).json()
    await _settle()
    cancelled = await client.post(f"/api/subagents/{started['subagent_id']}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["turn"]["status"] == "cancelled"
    assert started["turn_id"] in chats.cancelled_turns
    # Kept subagents stay open after a cancelled turn.
    assert service.get(started["subagent_id"]).closed is False


async def test_failed_turn_reports_error(env) -> None:
    chats, service, client, tmp_path = env

    async def boom(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        raise RuntimeError("provider exploded")

    chats.behavior = boom
    started = (await client.post("/api/subagents", json=_body(tmp_path))).json()
    result = await _wait(client, started)
    assert result["status"] == "failed" and result["error"] == "provider exploded"


@pytest.mark.parametrize("retire", ["archive", "delete"])
async def test_parent_retirement_closes_subagents(env, retire: str) -> None:
    chats, service, client, tmp_path = env

    async def never(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await asyncio.Event().wait()
        return ""

    chats.behavior = never
    running = (await client.post("/api/subagents", json=_body(tmp_path))).json()
    await _settle()
    chats.behavior = chats.answer
    kept = (await client.post("/api/subagents", json=_body(tmp_path, keep=True))).json()
    await _wait(client, kept)
    if retire == "archive":
        await chats.archive_tab("parent")
    else:
        chats.delete_tab("parent")
    for _ in range(50):
        if service.get(running["subagent_id"]).closed and service.get(kept["subagent_id"]).closed:
            break
        await asyncio.sleep(0.01)
    assert service.get(running["subagent_id"]).close_reason == "parent tab archived or deleted"
    assert service.get(kept["subagent_id"]).closed is True
    assert (await _wait(client, running))["status"] == "cancelled"
    assert chats.tabs[running["tab_id"]].archived and chats.tabs[kept["tab_id"]].archived


async def test_validation_errors(env) -> None:
    chats, service, client, tmp_path = env
    cases: List[tuple[Dict[str, Any], int]] = [
        ({"agent_type": "terminal"}, 400),
        ({"agent_type": "nope"}, 422),
        ({"prompt": "   "}, 422),
        ({"effort": "high", "agent_type": "claude"}, 400),
        ({"effort": "galactic"}, 400),
        ({"env_preset": "bad"}, 400),
        ({"parent_tab_id": "missing"}, 404),
        ({"parent_tab_id": None, "cwd": "relative/dir"}, 400),
        ({"parent_tab_id": None}, 400),
        ({"timeout_seconds": 0}, 422),
    ]
    for extra, status in cases:
        response = await client.post("/api/subagents", json=_body(tmp_path, **extra))
        assert response.status_code == status, (extra, response.text)
    chats.add_tab("old", cwd=str(tmp_path), archived=True)
    response = await client.post("/api/subagents", json=_body(tmp_path, parent_tab_id="old"))
    assert response.status_code == 409
    assert chats.create_calls == []
    missing = await client.get("/api/subagents/sa-nope/turns/latest")
    assert missing.status_code == 404


async def test_restart_fails_inflight_turns_and_closes(tmp_path: Path) -> None:
    chats = FakeChats()
    chats.add_tab("parent", cwd=str(tmp_path))
    gate = asyncio.Event()

    async def slow(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await gate.wait()
        return "x"

    chats.behavior = slow
    path = tmp_path / "subagents.json"
    first = SubagentService(path, chats.runtime())
    await first.start()
    record, turn = await first.create(
        subagents_service.SubagentCreate(
            agent_type=AgentType.CODEX, prompt="p", parent_tab_id="parent"
        )
    )
    # Simulate a crash: the task dies without recording a result.
    task = first._tasks[turn.turn_id]
    first._shutting_down = True
    task.cancel()
    await asyncio.wait([task])
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "subagents": {record.id: {**record.model_dump(mode="json"), "closed": False}},
            }
        )
    )
    stored = read_document(path)
    stored["subagents"][record.id]["turns"][0]["status"] = "running"
    write_document(path, stored)
    # An orphan tab from a crash between tab creation and record update.
    chats.add_tab("orphan", cwd=str(tmp_path), subagent_id="sa-unknown")
    second = SubagentService(path, chats.runtime())
    await second.start()
    restored, restored_turn = await second.wait_turn(record.id, None)
    assert restored_turn.status.value == "failed"
    assert "restarted" in (restored_turn.error or "")
    assert restored.closed is True  # not kept → archived on recovery
    assert chats.tabs["orphan"].archived is True
    await second.stop()


def test_tab_record_parent_link_round_trip_and_legacy_normalization() -> None:
    from claude_hub.services.ttyd_manager import TTYDProcess

    linked = TTYDProcess(
        tab_id="child", port=1, name="child", parent_tab_id="parent", subagent_id="sa-1"
    )
    assert linked.to_dict()["parent_tab_id"] == "parent"
    assert linked.to_schema().subagent_id == "sa-1"
    # Records written before the link existed (missing or malformed) read as None.
    legacy = TTYDProcess(tab_id="old", port=2, name="old", parent_tab_id="", subagent_id=None)
    assert legacy.parent_tab_id is None and legacy.to_schema().parent_tab_id is None


# ── review follow-ups ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("parent_solo", "requested", "expected"),
    [
        (True, None, True),
        (False, None, False),
        (False, True, True),
        (True, False, False),
    ],
)
async def test_solo_mode_inherits_parent_unless_overridden(
    env, parent_solo: bool, requested: Optional[bool], expected: bool
) -> None:
    chats, service, client, tmp_path = env
    chats.add_tab("parent", cwd=str(tmp_path), solo_mode=parent_solo)
    extra = {} if requested is None else {"solo_mode": requested}
    started = (await client.post("/api/subagents", json=_body(tmp_path, **extra))).json()
    assert chats.create_calls[-1]["solo_mode"] is expected
    assert service.get(started["subagent_id"]).solo_mode is expected


async def test_solo_mode_defaults_on_without_parent(env) -> None:
    chats, service, client, tmp_path = env
    body = _body(tmp_path, parent_tab_id=None, cwd=str(tmp_path))
    assert (await client.post("/api/subagents", json=body)).status_code == 201
    assert chats.create_calls[-1]["solo_mode"] is True


@pytest.mark.parametrize(
    ("parent_type", "parent_solo", "requested", "expected"),
    [
        (None, False, None, True),
        (AgentType.MASO, False, None, True),
        (AgentType.TERMINAL, False, None, True),
        (AgentType.CLAUDE, True, None, True),
        (AgentType.CLAUDE, False, None, False),
        (AgentType.ANTIGRAVITY, True, False, False),
        (AgentType.ANTIGRAVITY, False, True, True),
    ],
)
async def test_antigravity_subagent_solo_mode_defaults_and_overrides(
    env,
    parent_type: Optional[AgentType],
    parent_solo: bool,
    requested: Optional[bool],
    expected: bool,
) -> None:
    chats, service, client, tmp_path = env
    extra: Dict[str, Any] = {"agent_type": "antigravity", "cwd": str(tmp_path)}
    if parent_type is None:
        extra["parent_tab_id"] = None
    else:
        chats.add_tab("parent", cwd=str(tmp_path), agent_type=parent_type, solo_mode=parent_solo)
    if requested is not None:
        extra["solo_mode"] = requested
    resp = await client.post("/api/subagents", json=_body(tmp_path, **extra))
    assert resp.status_code == 201, resp.text
    started = resp.json()
    assert chats.create_calls[-1]["solo_mode"] is expected
    assert service.get(started["subagent_id"]).solo_mode is expected


async def test_antigravity_subagent_inherits_parent_solo_mode_and_defaults_true_without_parent(
    env,
) -> None:
    chats, service, client, tmp_path = env
    chats.add_tab("parent", cwd=str(tmp_path), solo_mode=True)
    inherited = (
        await client.post(
            "/api/subagents",
            json=_body(tmp_path, agent_type="antigravity", model="gemini-4-carbon-high"),
        )
    ).json()
    assert chats.create_calls[-1]["agent_type"] == AgentType.ANTIGRAVITY
    assert chats.create_calls[-1]["solo_mode"] is True
    assert service.get(inherited["subagent_id"]).solo_mode is True

    parentless = (
        await client.post(
            "/api/subagents",
            json=_body(
                tmp_path,
                agent_type="antigravity",
                model="gemini-4-carbon-high",
                parent_tab_id=None,
                cwd=str(tmp_path),
            ),
        )
    ).json()
    assert chats.create_calls[-1]["solo_mode"] is True
    assert service.get(parentless["subagent_id"]).solo_mode is True

    explicit_off = (
        await client.post(
            "/api/subagents",
            json=_body(
                tmp_path,
                agent_type="antigravity",
                model="gemini-4-carbon-high",
                solo_mode=False,
            ),
        )
    ).json()
    assert chats.create_calls[-1]["solo_mode"] is False
    assert service.get(explicit_off["subagent_id"]).solo_mode is False


# ── workspace attribution ────────────────────────────────────────────────


async def test_subagent_inherits_resolved_workspace_attribution(env) -> None:
    chats, service, client, tmp_path = env
    chats.add_tab(
        "parent",
        cwd=str(tmp_path),
        solo_mode=True,
        workspace_id="ws-1",
        workspace_name="Repo",
    )
    seen: List[tuple] = []

    def resolve_workspace(parent: Optional[TerminalTab], cwd: str) -> Any:
        seen.append((parent.id if parent else None, cwd))
        return ("ws-1", "Repo")

    chats.resolve_workspace = resolve_workspace
    # The env fixture built the service before the seam was set; rebuild it.
    service.runtime = chats.runtime()
    started = (await client.post("/api/subagents", json=_body(tmp_path))).json()
    assert seen == [("parent", str(tmp_path))]
    call = chats.create_calls[-1]
    assert call["workspace_id"] == "ws-1"
    assert call["workspace_name"] == "Repo"
    # Display-only: the child tab is stamped but has no managed role.
    child = chats.tabs[started["tab_id"]]
    assert child.workspace_id == "ws-1"
    assert child.workspace_name == "Repo"
    assert child.workspace_role is None
    assert child.managed_session_id is None


async def test_subagent_without_workspace_match_stays_unstamped(env) -> None:
    chats, service, client, tmp_path = env
    chats.resolve_workspace = lambda parent, cwd: None
    service.runtime = chats.runtime()
    assert (await client.post("/api/subagents", json=_body(tmp_path))).status_code == 201
    call = chats.create_calls[-1]
    assert call["workspace_id"] is None
    assert call["workspace_name"] is None


async def test_workspace_attribution_failure_never_blocks_spawn(env) -> None:
    chats, service, client, tmp_path = env

    def resolve_workspace(parent: Optional[TerminalTab], cwd: str) -> Any:
        raise RuntimeError("workspace subsystem unavailable")

    chats.resolve_workspace = resolve_workspace
    service.runtime = chats.runtime()
    response = await client.post("/api/subagents", json=_body(tmp_path))
    assert response.status_code == 201, response.text
    assert chats.create_calls[-1]["workspace_id"] is None


async def test_parent_remote_workspace_inherits_without_cwd_check(
    tmp_path: Path,
) -> None:
    import sys
    from types import SimpleNamespace

    from claude_hub.models import ExecutionTarget
    from claude_hub.services.subagents import _resolve_subagent_workspace

    remote = SimpleNamespace(
        id="ws-remote",
        name="Remote Repo",
        target=ExecutionTarget.REMOTE,
        path="/nonexistent",
    )
    parent = TerminalTab(
        id="parent",
        name="parent",
        cwd=str(tmp_path),
        port=0,
        created_at=datetime.now(timezone.utc),
        is_active=True,
        session_kind=SessionKind.CHAT,
        workspace_id="ws-remote",
    )
    wm_module = sys.modules["claude_hub.services.workspace_manager"]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            wm_module.workspace_manager,
            "get_workspace",
            lambda ws_id: remote if ws_id == "ws-remote" else None,
        )
        mp.setattr(
            wm_module.workspace_manager,
            "find_workspace_for_local_path",
            lambda path: None,
        )
        assert _resolve_subagent_workspace(parent, str(tmp_path)) == (
            "ws-remote",
            "Remote Repo",
        )


async def test_parent_workspace_cross_repo_child_falls_back_to_cwd_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    from types import SimpleNamespace

    from claude_hub.models import ExecutionTarget
    from claude_hub.services.subagents import _resolve_subagent_workspace

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    other_root = tmp_path / "other"
    other_root.mkdir()
    local_ws = SimpleNamespace(
        id="ws-local",
        name="Repo",
        target=ExecutionTarget.LOCAL,
        path=str(repo_root),
    )
    other_ws = SimpleNamespace(id="ws-other", name="Other", target=ExecutionTarget.LOCAL)
    parent = TerminalTab(
        id="parent",
        name="parent",
        cwd=str(repo_root),
        port=0,
        created_at=datetime.now(timezone.utc),
        is_active=True,
        session_kind=SessionKind.CHAT,
        workspace_id="ws-local",
    )

    def fake_find(path: str) -> Any:
        return other_ws if str(other_root) in path else None

    wm_module = sys.modules["claude_hub.services.workspace_manager"]
    monkeypatch.setattr(
        wm_module.workspace_manager,
        "get_workspace",
        lambda ws_id: local_ws if ws_id == "ws-local" else None,
    )
    monkeypatch.setattr(wm_module.workspace_manager, "find_workspace_for_local_path", fake_find)
    # Child cwd inside the parent's non-git workspace path -> inherit.
    inside = repo_root / "subdir"
    inside.mkdir()
    assert _resolve_subagent_workspace(parent, str(inside)) == ("ws-local", "Repo")
    # Child cwd elsewhere -> parent rejected, cwd lookup supplies other_ws.
    assert _resolve_subagent_workspace(parent, str(other_root)) == ("ws-other", "Other")
    # Unstamped parent resolves purely from cwd.
    plain_parent = parent.model_copy(update={"workspace_id": None})
    assert _resolve_subagent_workspace(plain_parent, str(other_root)) == (
        "ws-other",
        "Other",
    )
    assert _resolve_subagent_workspace(plain_parent, str(tmp_path / "nowhere-x")) is None


async def test_subagent_summary_lists_bounded_last_answer(env) -> None:
    chats, service, client, tmp_path = env

    async def long_answer(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await asyncio.sleep(0)
        return "Line 1\nLine 2\n" + "x" * 400

    chats.behavior = long_answer
    started = (await client.post("/api/subagents", json=_body(tmp_path))).json()
    await _wait(client, started)
    await _settle()
    listed = await client.get(
        "/api/subagents", params={"parent_tab_id": "parent", "include_closed": "true"}
    )
    assert listed.status_code == 200, listed.text
    rows = listed.json()
    assert len(rows) == 1
    summary = rows[0]["last_summary"]
    assert summary is not None
    assert "\n" not in summary
    assert summary.startswith("Line 1 Line 2 xxxxxx")
    from claude_hub.models.subagent import SUBAGENT_SUMMARY_MAX_CHARS

    assert len(summary) == SUBAGENT_SUMMARY_MAX_CHARS + 1  # ellipsis suffix
    assert summary.endswith("…")


# ── workspace attribution (resolver policy with a stubbed manager) ───────


@pytest.mark.parametrize("solo", [False, True])
async def test_interaction_required_explains_how_to_proceed(env, solo: bool) -> None:
    chats, service, client, tmp_path = env

    async def asks(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        raise SubagentInteractionRequired("Chat turn requires an approval or answer in Web Chat")

    chats.behavior = asks
    started = (await client.post("/api/subagents", json=_body(tmp_path, solo_mode=solo))).json()
    result = await _wait(client, started)
    assert result["status"] == "failed"
    assert started["tab_id"] in result["error"] and "--keep" in result["error"]
    assert ("Re-run with --solo" in result["error"]) is (not solo)


async def test_nesting_depth_is_limited(env) -> None:
    chats, service, client, tmp_path = env
    chats.add_tab("child", cwd=str(tmp_path), subagent_id="sa-a", parent_tab_id="parent")
    chats.add_tab("grandchild", cwd=str(tmp_path), subagent_id="sa-b", parent_tab_id="child")
    allowed = await client.post("/api/subagents", json=_body(tmp_path, parent_tab_id="child"))
    assert allowed.status_code == 201, allowed.text
    refused = await client.post("/api/subagents", json=_body(tmp_path, parent_tab_id="grandchild"))
    assert refused.status_code == 400
    assert "nesting limit" in refused.json()["detail"]
    assert len(chats.create_calls) == 1


@pytest.mark.parametrize("identity", ["tab", "subagent-id"])
async def test_subagent_caller_cannot_escape_depth_or_parent(env, identity: str) -> None:
    chats, service, client, tmp_path = env
    # A depth-1 subagent (record + tab) calling `agent run`.
    record, _turn = await service.create(
        subagents_service.SubagentCreate(
            agent_type=AgentType.CODEX, prompt="p", parent_tab_id="parent", keep=True
        )
    )
    assert record.tab_id
    caller = (
        {"caller_tab_id": record.tab_id} if identity == "tab" else {"caller_subagent_id": record.id}
    )
    unlinked = await client.post(
        "/api/subagents",
        json=_body(tmp_path, parent_tab_id=None, cwd=str(tmp_path), **caller),
    )
    assert unlinked.status_code == 400 and "--no-parent" in unlinked.json()["detail"]
    other = await client.post("/api/subagents", json=_body(tmp_path, keep=True, **caller))
    assert other.status_code == 201, other.text
    # Linked to the caller, whatever parent the request named.
    assert chats.create_calls[-1]["parent_tab_id"] == record.tab_id
    grandchild = service.get(other.json()["subagent_id"])
    assert grandchild.parent_tab_id == record.tab_id
    # The depth-2 subagent cannot go deeper, with or without a parent.
    deep = {"caller_tab_id": grandchild.tab_id}
    for extra in ({}, {"parent_tab_id": None, "cwd": str(tmp_path)}):
        refused = await client.post("/api/subagents", json=_body(tmp_path, **extra, **deep))
        assert refused.status_code == 400 and "nesting limit" in refused.json()["detail"]
    # Closing the caller cascades to the subagent it started.
    await service.close(record.id)
    await _eventually(lambda: grandchild.closed)


async def test_top_level_caller_may_run_unlinked_and_unknown_subagent_is_refused(
    env,
) -> None:
    chats, service, client, tmp_path = env
    body = _body(tmp_path, parent_tab_id=None, cwd=str(tmp_path), caller_tab_id="parent")
    assert (await client.post("/api/subagents", json=body)).status_code == 201
    assert chats.create_calls[-1]["parent_tab_id"] is None
    ghost = await client.post("/api/subagents", json=_body(tmp_path, caller_subagent_id="sa-x"))
    assert ghost.status_code == 409


async def test_closed_is_reported_only_after_the_tab_is_archived(env) -> None:
    chats, service, client, tmp_path = env
    seen: List[bool] = []
    real_archive = chats.archive_tab

    async def archive(tab_id: str) -> None:
        seen.extend(r.closed for r in service.list_subagents(include_closed=True))
        await asyncio.sleep(0.02)
        await real_archive(tab_id)

    service.runtime.archive_tab = archive
    started = (await client.post("/api/subagents", json=_body(tmp_path))).json()
    record = service.get(started["subagent_id"])
    await _eventually(lambda: record.closed)
    assert chats.tabs[started["tab_id"]].archived is True
    assert seen == [False]


async def test_stop_persists_state_one_last_time(env) -> None:
    chats, service, client, tmp_path = env
    started = (await client.post("/api/subagents", json=_body(tmp_path, keep=True))).json()
    await _wait(client, started)
    record = service.get(started["subagent_id"])
    record.name = "renamed in memory only"
    await service.stop()
    stored = read_document((tmp_path / "subagents.json"))
    assert stored["subagents"][record.id]["name"] == "renamed in memory only"


async def test_create_in_flight_during_shutdown_spawns_nothing(env) -> None:
    chats, service, client, tmp_path = env
    chats.create_delay = 0.1
    pending = asyncio.ensure_future(client.post("/api/subagents", json=_body(tmp_path)))
    await _eventually(lambda: bool(chats.create_calls))
    await service.stop()
    response = await pending
    assert response.status_code == 503, response.text
    assert "shutting down" in response.json()["detail"]
    assert chats.tabs["sub-tab-1"].archived is True
    assert chats.sent == [] and service._background == set()
    assert service.list_subagents(include_closed=True) == []
    stored = read_document((tmp_path / "subagents.json"))
    assert stored["subagents"] == {}


def test_subagent_chats_get_guidance_without_agent_run_recipe() -> None:
    from claude_hub.services.agent_stream.providers.guidance import (
        HUB_RUNTIME_GUIDANCE,
        SUBAGENT_HUB_RUNTIME_GUIDANCE,
    )

    assert "agent run" in HUB_RUNTIME_GUIDANCE
    assert "agent run" not in SUBAGENT_HUB_RUNTIME_GUIDANCE
    assert "Task tools:" in SUBAGENT_HUB_RUNTIME_GUIDANCE


@pytest.mark.parametrize(
    ("link", "is_subagent"), [("none", False), ("tab", True), ("env_only", False)]
)
async def test_first_turn_guidance_omits_recipe_for_subagent_tabs(
    monkeypatch: pytest.MonkeyPatch, link: str, is_subagent: bool
) -> None:
    from unittest.mock import AsyncMock

    from claude_hub.services.agent_stream.native import CodexNativeSession
    from tests.test_native_goal_transport import _session

    session = _session()
    if link == "tab":
        session.subagent_id = "sa-1"
    elif link == "env_only":
        # A stale env key (e.g. an old copy) does not make an ordinary Chat a subagent.
        session.env = {**session.env, "CLAUDE_HUB_SUBAGENT_ID": "sa-1"}
    transport = CodexNativeSession(session)
    monkeypatch.setattr(transport, "_prepare_turn_context", AsyncMock(return_value=""))
    wrapped, _ = await transport._with_first_turn_prefixes("hello")
    assert "Task tools:" in wrapped
    assert ("claude-hub agent run" in wrapped) is (not is_subagent)


async def test_final_text_and_turn_history_are_bounded(env) -> None:
    chats, service, client, tmp_path = env

    async def huge(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        return "x" * 70_000

    chats.behavior = huge
    body = _body(tmp_path, keep=True, call_id="c-trim")
    started = (await client.post("/api/subagents", json=body)).json()
    result = await _wait(client, started)
    assert result["final_text_truncated"] is True
    assert len(result["final_text"]) < 64_200 and "truncated by Claude Hub" in result["final_text"]
    chats.behavior = chats.answer
    url = f"/api/subagents/{started['subagent_id']}/turns"
    for index in range(22):
        follow = await client.post(url, json={"prompt": f"q{index}"})
        assert follow.status_code == 201, follow.text
        await _wait(client, follow.json())
    record = service.get(started["subagent_id"])
    assert len(record.turns) == 21  # the first turn plus the last 20
    assert record.turns[0].turn_id == started["turn_id"]
    assert record.turns[-1].final_text == "ANSWER: q21"
    # The create call_id still replays after trimming.
    replay = await client.post("/api/subagents", json=body)
    assert replay.json()["turn_id"] == started["turn_id"]


async def test_state_is_written_off_the_event_loop(env, monkeypatch) -> None:
    import threading

    chats, service, client, tmp_path = env
    writers: List[int] = []
    real = service._write_state

    def spy(state: Dict[str, Any]) -> None:
        writers.append(threading.get_ident())
        real(state)

    monkeypatch.setattr(service, "_write_state", spy)
    started = (await client.post("/api/subagents", json=_body(tmp_path))).json()
    await _wait(client, started)
    assert writers and threading.get_ident() not in writers


async def test_concurrent_saves_land_in_call_order(env, monkeypatch) -> None:
    chats, service, client, tmp_path = env
    started = (await client.post("/api/subagents", json=_body(tmp_path, keep=True))).json()
    await _wait(client, started)
    record = service.get(started["subagent_id"])
    names = ["a", "b", "c", "d"]

    async def rename(name: str) -> None:
        record.name = name
        await service._save()

    await asyncio.gather(*(rename(n) for n in names))
    stored = read_document((tmp_path / "subagents.json"))
    assert stored["subagents"][record.id]["name"] == "d"


async def test_failed_create_save_archives_tab_and_retry_succeeds(env, monkeypatch) -> None:
    chats, service, client, tmp_path = env
    real = service._write_state
    failures = [OSError("disk full")]

    def flaky(state: Dict[str, Any]) -> None:
        if failures:
            raise failures.pop()
        real(state)

    monkeypatch.setattr(service, "_write_state", flaky)
    body = _body(tmp_path, call_id="call-save")
    failed = await client.post("/api/subagents", json=body)
    assert failed.status_code == 503
    assert "same call_id" in failed.json()["detail"]
    assert chats.tabs["sub-tab-1"].archived is True
    assert service.list_subagents(include_closed=True) == []
    assert chats.sent == []
    retried = await client.post("/api/subagents", json=body)
    assert retried.status_code == 201, retried.text
    assert retried.json()["tab_id"] == "sub-tab-2"
    assert (await _wait(client, retried.json()))["status"] == "completed"


async def test_failed_follow_up_save_leaves_no_running_turn(env, monkeypatch) -> None:
    chats, service, client, tmp_path = env
    started = (await client.post("/api/subagents", json=_body(tmp_path, keep=True))).json()
    await _wait(client, started)

    def broken(state: Dict[str, Any]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(service, "_write_state", broken)
    url = f"/api/subagents/{started['subagent_id']}/turns"
    response = await client.post(url, json={"prompt": "more", "call_id": "f-x"})
    assert response.status_code == 503
    assert len(service.get(started["subagent_id"]).turns) == 1
    assert len(chats.sent) == 1


async def test_concurrent_same_call_id_creates_one_subagent_while_tab_starts(
    env,
) -> None:
    chats, service, client, tmp_path = env
    chats.create_delay = 0.1
    body = _body(tmp_path, call_id="call-slow")
    responses = await asyncio.gather(*(client.post("/api/subagents", json=body) for _ in range(3)))
    assert {r.status_code for r in responses} == {201}
    assert len({r.json()["turn_id"] for r in responses}) == 1
    assert len(chats.create_calls) == 1


async def test_cancel_targets_only_the_given_turn(env) -> None:
    chats, service, client, tmp_path = env
    gate = asyncio.Event()

    async def slow(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await gate.wait()
        return "late"

    started = (await client.post("/api/subagents", json=_body(tmp_path, keep=True))).json()
    await _wait(client, started)
    chats.behavior = slow
    url = f"/api/subagents/{started['subagent_id']}"
    second = (await client.post(f"{url}/turns", json={"prompt": "two"})).json()
    await _settle()
    # Cancelling the earlier, finished turn must not touch the running one.
    stale = await client.post(f"{url}/cancel", params={"turn_id": started["turn_id"]})
    assert stale.json()["turn"]["status"] == "completed"
    assert service.get(started["subagent_id"]).turns[-1].status.value == "running"
    current = await client.post(f"{url}/cancel", params={"turn_id": second["turn_id"]})
    assert current.json()["turn"]["status"] == "cancelled"
    missing = await client.post(f"{url}/cancel", params={"turn_id": "nope"})
    assert missing.status_code == 404


async def test_non_kept_archive_waits_for_grace_and_stop_joins_pending_close(
    tmp_path: Path,
) -> None:
    chats = FakeChats()
    chats.add_tab("parent", cwd=str(tmp_path))
    service = SubagentService(
        tmp_path / "subagents.json", chats.runtime(), archive_grace_seconds=0.3
    )
    await service.start()
    record, turn = await service.create(
        subagents_service.SubagentCreate(
            agent_type=AgentType.CODEX, prompt="p", parent_tab_id="parent"
        )
    )
    await service.wait_turn(record.id, turn.turn_id, 5)
    assert turn.status.value == "completed"
    assert record.tab_id is not None
    await asyncio.sleep(0.05)
    assert not record.closed and not chats.tabs[record.tab_id].archived
    await _eventually(lambda: chats.tabs[record.tab_id or ""].archived)
    assert record.closed

    # A close still in its grace period is tracked and joined by stop().
    second, second_turn = await service.create(
        subagents_service.SubagentCreate(
            agent_type=AgentType.CODEX, prompt="q", parent_tab_id="parent"
        )
    )
    await service.wait_turn(second.id, second_turn.turn_id, 5)
    await _eventually(lambda: any("close" in t.get_name() for t in service._background))
    await service.stop()
    assert service._background == set()
    assert not second.closed  # the next start's reconciliation closes it
    restarted = SubagentService(tmp_path / "subagents.json", chats.runtime())
    await restarted.start()
    assert restarted.get(second.id).closed
    assert chats.tabs[second.tab_id or ""].archived
    await restarted.stop()


async def test_prefer_final_text_returns_answer_after_last_tool_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from claude_hub.api import agent_stream as stream_api
    from claude_hub.models.agent_stream import AgentStreamEventType
    from claude_hub.services import dot as dot_module

    monkeypatch.setattr(
        dot_module,
        "get_dot_service",
        lambda: SimpleNamespace(is_dot_tab=lambda _t: False),
    )
    payload = {
        "assistant_text": "Reading.\nDone: 3 fixes.",
        "final_text": "Done: 3 fixes.",
    }

    class Manager:
        async def subscribe_completion(self, _session: Any) -> asyncio.Queue[Any]:
            queue: asyncio.Queue[Any] = asyncio.Queue()
            queue.put_nowait(
                SimpleNamespace(
                    turn_id="t-1",
                    type=AgentStreamEventType.TURN_COMPLETED,
                    payload=payload,
                )
            )
            return queue

        def unsubscribe_completion(self, _session_id: str, _queue: Any) -> None:
            pass

    async def dispatch(_tab_id: str, request: Any, **_kwargs: Any) -> str:
        return str(request.client_turn_id)

    session = SimpleNamespace(id="terminal-tab-tab-1", tab_id="tab-1")
    monkeypatch.setattr(stream_api, "_terminal_tab_session_or_404", lambda _tab_id: session)
    monkeypatch.setattr(stream_api, "_get_tab_tailer_manager", lambda: Manager())
    monkeypatch.setattr(stream_api, "_dispatch_tab_stream_input", dispatch)
    plain = await stream_api.dispatch_tab_chat_and_wait("tab-1", "hi", "t-1")
    preferred = await stream_api.dispatch_tab_chat_and_wait(
        "tab-1", "hi", "t-1", prefer_final_text=True
    )
    assert plain == "Reading.\nDone: 3 fixes."
    assert preferred == "Done: 3 fixes."


# ── real terminal manager: retirement listener and unarchive detach ──────


def _real_manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    import importlib

    from claude_hub.services.ttyd_manager import TTYDManager, TTYDProcess

    ttyd_manager_module = importlib.import_module("claude_hub.services.ttyd_manager")

    runtime_home = tmp_path / "runtime"
    runtime_home.mkdir()
    monkeypatch.setattr(ttyd_manager_module, "_RUNTIME_HOME", runtime_home)
    monkeypatch.setattr(ttyd_manager_module, "STATE_FILE", runtime_home / "tabs.json")
    monkeypatch.setattr(ttyd_manager_module, "ORDER_FILE", runtime_home / "tab_order.json")
    monkeypatch.setattr(ttyd_manager_module, "LAUNCH_ENV_DIR", runtime_home / "launch_env")

    async def fake_stop(self: TTYDProcess, kill_tmux: bool = False) -> None:
        return None

    async def fake_stop_session_stream(session_id: str) -> None:
        return None

    async def fake_ensure_tab_running(self: TTYDManager, tab_id: str) -> None:
        return None

    monkeypatch.setattr(TTYDProcess, "stop", fake_stop)
    monkeypatch.setattr(
        "claude_hub.services.agent_stream.tailer.stop_session_stream",
        fake_stop_session_stream,
    )
    monkeypatch.setattr(TTYDManager, "ensure_tab_running", fake_ensure_tab_running)
    manager = TTYDManager.__new__(TTYDManager)
    manager._maso_archive_source = None
    manager._next_port = 14000
    manager.processes = {}
    manager._tab_order = []
    manager._start_locks = {}
    for index, (tab_id, parent_id) in enumerate([("parent", None), ("child", "parent")]):
        process = TTYDProcess(
            tab_id=tab_id,
            port=14001 + index,
            name=tab_id,
            agent_type=AgentType.CLAUDE,
            session_kind=SessionKind.CHAT,
            cwd=str(tmp_path),
            env={"CLAUDE_HUB_SUBAGENT_ID": "sa-real"} if parent_id else None,
            parent_tab_id=parent_id,
            subagent_id="sa-real" if parent_id else None,
        )
        manager.processes[tab_id] = process
        manager._tab_order.append(tab_id)
    return manager


def _seed_record(path: Path, tmp_path: Path, *, keep: bool = True) -> None:
    now = datetime.now(timezone.utc).isoformat()
    record = {
        "id": "sa-real",
        "tab_id": "child",
        "parent_tab_id": "parent",
        "agent_type": "codex",
        "cwd": str(tmp_path),
        "name": "child",
        "keep": keep,
        "created_at": now,
        "turns": [
            {
                "turn_id": "turn-1",
                "status": "completed",
                "final_text": "ok",
                "started_at": now,
                "completed_at": now,
                "timeout_seconds": 60,
            }
        ],
    }
    path.write_text(json.dumps({"version": 1, "subagents": {"sa-real": record}}))


def _manager_runtime(manager: Any) -> SubagentRuntime:
    async def no_turns(*_args: Any, **_kwargs: Any) -> str:
        raise AssertionError("no turn expected")

    return SubagentRuntime(
        create_tab=manager.create_tab,
        run_turn=no_turns,
        archive_tab=manager.archive_tab,
        get_tab=manager.get_tab,
        list_tabs=lambda: [p.to_schema() for p in manager.processes.values()],
        resolve_env=lambda _preset, env: env,
    )


@pytest.mark.parametrize("retire", ["archive", "delete"])
async def test_real_manager_parent_retirement_notifies_service(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, retire: str
) -> None:
    manager = _real_manager(monkeypatch, tmp_path)
    path = tmp_path / "subagents.json"
    _seed_record(path, tmp_path)
    service = SubagentService(path, _manager_runtime(manager), archive_grace_seconds=0)
    await service.start()
    assert not service.get("sa-real").closed
    if retire == "archive":
        await manager.archive_tab("parent")
    else:
        assert await manager.delete_tab("parent") is True
    await _eventually(lambda: service.get("sa-real").closed)
    assert service.get("sa-real").close_reason == "parent tab archived or deleted"
    await _eventually(lambda: manager.get_tab("child").archived)
    await service.stop()


async def test_unarchive_rejects_subagent_tab_and_preserves_subagent_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manager = _real_manager(monkeypatch, tmp_path)
    manager.processes["child"].workspace_id = "ws-display"
    manager.processes["child"].workspace_name = "Display WS"
    path = tmp_path / "subagents.json"
    _seed_record(path, tmp_path)
    service = SubagentService(path, _manager_runtime(manager), archive_grace_seconds=0)
    await service.start()
    await manager.archive_tab("child")
    await _eventually(lambda: service.get("sa-real").closed)
    with pytest.raises(ValueError, match="Hub subagent tabs are managed by Claude Hub"):
        await manager.unarchive_tab("child")
    child = manager.get_tab("child")
    assert child is not None and child.archived is True
    assert child.subagent_id == "sa-real" and child.parent_tab_id == "parent"
    assert child.workspace_id == "ws-display" and child.workspace_name == "Display WS"
    assert child.env.get("CLAUDE_HUB_SUBAGENT_ID") == "sa-real"
    await service.stop()


async def test_viewed_non_kept_subagent_archives_without_detaching_on_grace(
    tmp_path: Path,
) -> None:
    chats = FakeChats()
    chats.add_tab(
        "parent",
        cwd=str(tmp_path),
        workspace_id="ws-display",
        workspace_name="Display WS",
    )
    detach_calls: list[str] = []

    def detach_tab(tab_id: str) -> Optional[TerminalTab]:
        detach_calls.append(tab_id)
        return chats.tabs.get(tab_id)

    runtime = dataclasses.replace(
        chats.runtime(),
        resolve_workspace=lambda _parent, _cwd: ("ws-display", "Display WS"),
        detach_tab=detach_tab,
    )
    service = SubagentService(tmp_path / "subagents.json", runtime, archive_grace_seconds=0.1)
    await service.start()
    record, turn = await service.create(
        subagents_service.SubagentCreate(
            agent_type=AgentType.CODEX, prompt="p", parent_tab_id="parent"
        )
    )
    await service.wait_turn(record.id, turn.turn_id, 5)
    assert record.tab_id is not None
    # Inspecting/viewing a subagent tab during the grace window must never detach
    # it into a manual user Chat; it still closes and archives cleanly.
    chats.tabs[record.tab_id] = chats.tabs[record.tab_id].model_copy(
        update={"last_viewed_at": datetime.now(timezone.utc)}
    )
    await _eventually(lambda: record.closed)
    assert detach_calls == []
    assert record.close_reason == "turn completed"
    tab = chats.tabs[record.tab_id]
    assert tab.archived is True
    assert tab.subagent_id == record.id and tab.parent_tab_id == "parent"
    assert tab.workspace_id == "ws-display" and tab.workspace_name == "Display WS"
    await service.stop()


async def test_codex_chat_tab_cold_start_skips_terminal_rollout_quarantine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import importlib

    from claude_hub.services.ttyd_manager import TTYDProcess

    ttyd_manager_module = importlib.import_module("claude_hub.services.ttyd_manager")
    manager = _real_manager(monkeypatch, tmp_path)
    started_tabs: list[str] = []

    async def fake_start(self: TTYDProcess) -> None:
        started_tabs.append(self.tab_id)

    async def fake_tmux_exists(_name: str) -> bool:
        return False

    monkeypatch.setattr(TTYDProcess, "start", fake_start)
    monkeypatch.setattr(ttyd_manager_module, "_tmux_session_exists_async", fake_tmux_exists)
    codex_chat = TTYDProcess(
        tab_id="codex-chat",
        port=14010,
        name="codex-chat",
        agent_type=AgentType.CODEX,
        session_kind=SessionKind.CHAT,
        cwd=str(tmp_path),
        agent_session_id="01a1c99c-47a0-7190-8056-8a8c1da435ac",
        agent_session_id_verified=True,
    )
    manager.processes["codex-chat"] = codex_chat
    await manager._start_missing_tab_identity_safe(codex_chat)
    assert started_tabs == ["codex-chat"]
    assert codex_chat.agent_session_id == "01a1c99c-47a0-7190-8056-8a8c1da435ac"
    assert codex_chat.agent_session_id_verified is True
    assert codex_chat.resume_quarantined is False


async def test_reconciliation_archives_orphans_but_keeps_detached_tabs(
    tmp_path: Path,
) -> None:
    chats = FakeChats()
    chats.add_tab("parent", cwd=str(tmp_path))
    chats.add_tab("orphan", cwd=str(tmp_path), subagent_id="sa-gone", parent_tab_id="parent")
    chats.add_tab("parent-only-orphan", cwd=str(tmp_path), parent_tab_id="parent")
    chats.add_tab("detached", cwd=str(tmp_path))  # a restored subagent: link cleared
    chats.add_tab("stale-owner", cwd=str(tmp_path), subagent_id="sa-real")
    path = tmp_path / "subagents.json"
    _seed_record(path, tmp_path)
    stored = read_document(path)
    stored["subagents"]["sa-real"]["tab_id"] = "detached"
    write_document(path, stored)
    service = SubagentService(path, chats.runtime(), archive_grace_seconds=0)
    await service.start()
    assert chats.tabs["orphan"].archived is True
    assert chats.tabs["parent-only-orphan"].archived is True
    assert chats.tabs["stale-owner"].archived is True  # record points at another tab
    # Its record closes (the tab no longer belongs to it) but the tab stays live.
    assert service.get("sa-real").close_reason == "subagent tab detached"
    assert chats.tabs["detached"].archived is False
    await service.stop()


def test_load_state_backfills_subagent_id_from_launch_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manager = _real_manager(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc).isoformat()
    write_document(
        tmp_path / "runtime" / "tabs.json",
        {
            "version": 2,
            "tabs": [
                {
                    "id": "legacy-subagent",
                    "port": 14050,
                    "name": "antigravity subagent: review",
                    "agent_type": "antigravity",
                    "session_kind": "chat",
                    "cwd": str(tmp_path),
                    "created_at": now,
                    "solo_mode": True,
                    "env": {"CLAUDE_HUB_SUBAGENT_ID": "sa-legacy0001"},
                    "subagent_id": None,
                    "parent_tab_id": None,
                    "archived": False,
                }
            ],
            "pending_stream_cleanup": [],
        },
    )
    manager._load_state()
    loaded = manager.get_tab("legacy-subagent")
    assert loaded is not None
    assert loaded.subagent_id == "sa-legacy0001"


async def test_close_stays_open_and_retryable_when_the_tab_will_not_archive(
    env,
) -> None:
    chats, service, client, tmp_path = env
    started = (await client.post("/api/subagents", json=_body(tmp_path, keep=True))).json()
    assert (await _wait(client, started))["status"] == "completed"
    await _settle()
    working_archive = service.runtime.archive_tab

    async def broken_archive(tab_id: str) -> None:
        raise RuntimeError("runtime shutdown failed")

    service.runtime = dataclasses.replace(service.runtime, archive_tab=broken_archive)
    failed = await client.post(f"/api/subagents/{started['subagent_id']}/close")
    assert failed.status_code == 503
    assert service.get(started["subagent_id"]).closed is False
    assert chats.tabs[started["tab_id"]].archived is False

    service.runtime = dataclasses.replace(service.runtime, archive_tab=working_archive)
    closed = await client.post(f"/api/subagents/{started['subagent_id']}/close")
    assert closed.status_code == 200 and closed.json()["closed"] is True
    assert chats.tabs[started["tab_id"]].archived is True


async def test_close_retry_after_a_partial_archive_still_closes_children(env) -> None:
    chats, service, client, tmp_path = env
    parent = (await client.post("/api/subagents", json=_body(tmp_path, keep=True))).json()
    assert (await _wait(client, parent))["status"] == "completed"
    child_body = {**_body(tmp_path, keep=True), "parent_tab_id": parent["tab_id"]}
    child = (await client.post("/api/subagents", json=child_body)).json()
    assert (await _wait(client, child))["status"] == "completed"
    await _settle()
    working_archive = service.runtime.archive_tab

    async def partial_archive(tab_id: str) -> None:
        # Like the real manager: flagged archived, then shutdown fails before
        # the retirement callback runs.
        chats.tabs[tab_id] = chats.tabs[tab_id].model_copy(update={"archived": True})
        raise RuntimeError("runtime shutdown failed")

    service.runtime = dataclasses.replace(service.runtime, archive_tab=partial_archive)
    failed = await client.post(f"/api/subagents/{parent['subagent_id']}/close")
    assert failed.status_code == 503
    assert service.get(child["subagent_id"]).closed is False

    service.runtime = dataclasses.replace(service.runtime, archive_tab=working_archive)
    retried = await client.post(f"/api/subagents/{parent['subagent_id']}/close")
    assert retried.status_code == 200 and retried.json()["closed"] is True
    assert service.get(child["subagent_id"]).closed is True
    assert chats.tabs[child["tab_id"]].archived is True


async def test_parent_stays_open_until_its_child_closes(env) -> None:
    chats, service, client, tmp_path = env
    parent = (await client.post("/api/subagents", json=_body(tmp_path, keep=True))).json()
    assert (await _wait(client, parent))["status"] == "completed"
    child_body = {**_body(tmp_path, keep=True), "parent_tab_id": parent["tab_id"]}
    child = (await client.post("/api/subagents", json=child_body)).json()
    assert (await _wait(client, child))["status"] == "completed"
    await _settle()
    working_archive = service.runtime.archive_tab

    async def child_will_not_archive(tab_id: str) -> None:
        if tab_id == child["tab_id"]:
            raise RuntimeError("child runtime shutdown failed")
        await working_archive(tab_id)

    service.runtime = dataclasses.replace(service.runtime, archive_tab=child_will_not_archive)
    failed = await client.post(f"/api/subagents/{parent['subagent_id']}/close")
    assert failed.status_code == 503
    assert service.get(parent["subagent_id"]).closed is False
    assert service.get(child["subagent_id"]).closed is False

    service.runtime = dataclasses.replace(service.runtime, archive_tab=working_archive)
    retried = await client.post(f"/api/subagents/{parent['subagent_id']}/close")
    assert retried.status_code == 200
    assert service.get(child["subagent_id"]).closed is True


async def test_parent_close_waits_for_a_child_close_in_progress(env) -> None:
    chats, service, client, tmp_path = env
    parent = (await client.post("/api/subagents", json=_body(tmp_path, keep=True))).json()
    assert (await _wait(client, parent))["status"] == "completed"
    child_body = {**_body(tmp_path, keep=True), "parent_tab_id": parent["tab_id"]}
    child = (await client.post("/api/subagents", json=child_body)).json()
    assert (await _wait(client, child))["status"] == "completed"
    await _settle()
    child_record = service.get(child["subagent_id"])
    service._closing.add(child_record.id)  # another close owns the child

    async def finish_other_close() -> None:
        await asyncio.sleep(0.2)
        child_record.closed = True
        service._closing.discard(child_record.id)

    other = asyncio.create_task(finish_other_close())
    closed = await client.post(f"/api/subagents/{parent['subagent_id']}/close")
    await other
    assert closed.status_code == 200 and closed.json()["closed"] is True


async def test_startup_and_purge_delete_legacy_patrol_triage_records_and_tabs(
    tmp_path: Path,
) -> None:
    chats = FakeChats()
    chats.add_tab("patrol-tab-1", cwd=str(tmp_path), subagent_id="sa-patrol-1")
    chats.add_tab("keep-tab-1", cwd=str(tmp_path), subagent_id="sa-keep-1")
    fail_once = True

    async def flaky_delete_tab(tab_id: str) -> bool:
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise OSError("transient tab retirement failure")
        chats.delete_tab(tab_id)
        return True

    runtime = dataclasses.replace(chats.runtime(), delete_tab=flaky_delete_tab)
    path = tmp_path / "subagents.json"
    now = datetime.now(timezone.utc).isoformat()
    write_document(
        path,
        {
            "version": 1,
            "subagents": {
                "sa-patrol-1": {
                    "id": "sa-patrol-1",
                    "tab_id": "patrol-tab-1",
                    "agent_type": "maso",
                    "cwd": str(tmp_path),
                    "name": "Patrol triage: om_legacy_1",
                    "keep": False,
                    "closed": True,
                    "created_at": now,
                    "turns": [],
                },
                "sa-keep-1": {
                    "id": "sa-keep-1",
                    "tab_id": "keep-tab-1",
                    "agent_type": "codex",
                    "cwd": str(tmp_path),
                    "name": "Normal subagent",
                    "keep": True,
                    "closed": False,
                    "created_at": now,
                    "turns": [],
                },
            },
        },
    )
    # First start: delete_tab fails transiently; record and tab ownership must be retained!
    service = SubagentService(path, runtime, archive_grace_seconds=0)
    await service.start()
    assert {s.id for s in service.list_subagents(include_closed=True)} == {
        "sa-patrol-1",
        "sa-keep-1",
    }
    assert "patrol-tab-1" in chats.tabs
    await service.stop()

    # Second start: delete_tab succeeds; record and tab are now durably removed.
    restarted = SubagentService(path, runtime, archive_grace_seconds=0)
    await restarted.start()
    remaining_ids = [s.id for s in restarted.list_subagents(include_closed=True)]
    assert remaining_ids == ["sa-keep-1"]
    assert "patrol-tab-1" not in chats.tabs
    assert "keep-tab-1" in chats.tabs
    stored = read_document(path)
    assert list(stored["subagents"].keys()) == ["sa-keep-1"]
    await restarted.stop()


async def test_shared_subagent_priority_defaults_and_explicit_overrides(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.models.goal_run import SubagentModelPreference
    from claude_hub.services import cross_review_settings, cross_reviewer
    from claude_hub.services.agent_stream import native

    monkeypatch.setattr(
        native,
        "native_provider_binary_available",
        lambda provider: provider
        in {
            AgentType.CODEX,
            AgentType.CLAUDE,
            AgentType.CURSOR,
        },
    )

    chats, service, client, tmp_path = env
    monkeypatch.setattr(cross_review_settings, "resolve_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(
        cross_reviewer, "read_cached_quota_map", lambda: asyncio.sleep(0, result={})
    )

    cross_review_settings.write_subagent_settings(
        cross_review_settings.SubagentPrioritySettings(
            preferred_candidates=[
                SubagentModelPreference(provider="codex", model="gpt-5.4", effort="high"),
                SubagentModelPreference(provider="claude", model="opus"),
            ]
        )
    )

    # 1. Omitted provider/model/effort resolves from the highest-priority saved entry.
    omitted_resp = await client.post(
        "/api/subagents",
        json={
            "prompt": "delegate with saved defaults",
            "cwd": str(tmp_path),
            "keep": True,
        },
    )
    assert omitted_resp.status_code == 201, omitted_resp.text
    omitted_record = service.get(omitted_resp.json()["subagent_id"])
    assert omitted_record.agent_type == AgentType.CODEX
    assert omitted_record.model == "gpt-5.4"
    assert omitted_record.effort == "high"
    assert chats.create_calls[-1]["env"]["CODEX_MODEL"] == "gpt-5.4"
    assert chats.create_calls[-1]["env"]["CODEX_REASONING_EFFORT"] == "high"

    # 2. Explicit provider with omitted model fills model from that provider's saved entry.
    provider_only_resp = await client.post(
        "/api/subagents",
        json={
            "agent_type": "claude",
            "prompt": "delegate to claude",
            "cwd": str(tmp_path),
            "keep": True,
        },
    )
    assert provider_only_resp.status_code == 201, provider_only_resp.text
    provider_record = service.get(provider_only_resp.json()["subagent_id"])
    assert provider_record.agent_type == AgentType.CLAUDE
    assert provider_record.model == "opus"
    assert provider_record.effort is None
    assert chats.create_calls[-1]["env"]["ANTHROPIC_MODEL"] == "opus"

    # 3. Explicit provider/model/effort overrides win over saved defaults.
    explicit_resp = await client.post(
        "/api/subagents",
        json={
            "agent_type": "codex",
            "model": "gpt-5.4-mini",
            "effort": "low",
            "prompt": "explicit override",
            "cwd": str(tmp_path),
            "keep": True,
        },
    )
    assert explicit_resp.status_code == 201, explicit_resp.text
    explicit_record = service.get(explicit_resp.json()["subagent_id"])
    assert explicit_record.agent_type == AgentType.CODEX
    assert explicit_record.model == "gpt-5.4-mini"
    assert explicit_record.effort == "low"
    assert chats.create_calls[-1]["env"]["CODEX_MODEL"] == "gpt-5.4-mini"
    assert chats.create_calls[-1]["env"]["CODEX_REASONING_EFFORT"] == "low"

    # 4. Explicit req.env model/effort values win over saved defaults when req.model/req.effort are omitted (F3).
    env_override_resp = await client.post(
        "/api/subagents",
        json={
            "agent_type": "codex",
            "env": {
                "CODEX_MODEL": "explicit-env-model",
                "CODEX_REASONING_EFFORT": "low",
            },
            "prompt": "explicit env override",
            "cwd": str(tmp_path),
            "keep": True,
        },
    )
    assert env_override_resp.status_code == 201, env_override_resp.text
    env_record = service.get(env_override_resp.json()["subagent_id"])
    assert env_record.agent_type == AgentType.CODEX
    assert env_record.model == "explicit-env-model"
    assert env_record.effort == "low"
    assert chats.create_calls[-1]["env"]["CODEX_MODEL"] == "explicit-env-model"
    assert chats.create_calls[-1]["env"]["CODEX_REASONING_EFFORT"] == "low"

    # 5. Quota-aware omitted-provider fallback when preferences are empty or all exhausted (F2).
    from claude_hub.models import ProviderQuota, QuotaLimit

    quota_calls = 0

    async def fake_quota_codex_over():
        nonlocal quota_calls
        quota_calls += 1
        return {
            "codex": ProviderQuota(
                provider="codex",
                available=True,
                state="over",
                stale=False,
                limits=[
                    QuotaLimit(scope="5h", label="5-hour limit", state="over", used_percent=100)
                ],
            ),
            "claude": ProviderQuota(
                provider="claude",
                available=True,
                state="within",
                stale=False,
            ),
        }

    monkeypatch.setattr(cross_reviewer, "read_cached_quota_map", fake_quota_codex_over)
    # 5a: Empty preferences still consults quota and selects healthy Claude instead of exhausted Codex.
    cross_review_settings.write_subagent_settings(
        cross_review_settings.SubagentPrioritySettings(preferred_candidates=[])
    )
    empty_pref_resp = await client.post(
        "/api/subagents",
        json={
            "prompt": "empty prefs quota fallback",
            "cwd": str(tmp_path),
            "keep": True,
        },
    )
    assert empty_pref_resp.status_code == 201, empty_pref_resp.text
    assert quota_calls >= 1
    empty_pref_record = service.get(empty_pref_resp.json()["subagent_id"])
    assert empty_pref_record.agent_type == AgentType.CLAUDE

    # 5b: Saved preferences all exhausted falls back to healthy Claude instead of resurrecting exhausted Codex.
    cross_review_settings.write_subagent_settings(
        cross_review_settings.SubagentPrioritySettings(
            preferred_candidates=[
                SubagentModelPreference(provider="codex", model="gpt-5.4", effort="high")
            ]
        )
    )
    exhausted_pref_resp = await client.post(
        "/api/subagents",
        json={
            "prompt": "all prefs exhausted fallback",
            "cwd": str(tmp_path),
            "keep": True,
        },
    )
    assert exhausted_pref_resp.status_code == 201, exhausted_pref_resp.text
    exhausted_pref_record = service.get(exhausted_pref_resp.json()["subagent_id"])
    assert exhausted_pref_record.agent_type == AgentType.CLAUDE

    # 5c: Authoritatively not_configured provider is skipped in favor of healthy provider (R3).
    async def fake_quota_codex_not_configured():
        return {
            "codex": ProviderQuota(
                provider="codex",
                available=False,
                state="not_configured",
                stale=False,
                message="Codex is not configured on this deployment.",
            ),
            "claude": ProviderQuota(
                provider="claude",
                available=True,
                state="within",
                stale=False,
            ),
        }

    monkeypatch.setattr(cross_reviewer, "read_cached_quota_map", fake_quota_codex_not_configured)
    cross_review_settings.write_subagent_settings(
        cross_review_settings.SubagentPrioritySettings(preferred_candidates=[])
    )
    not_conf_resp = await client.post(
        "/api/subagents",
        json={
            "prompt": "skip not_configured codex",
            "cwd": str(tmp_path),
            "keep": True,
        },
    )
    assert not_conf_resp.status_code == 201, not_conf_resp.text
    assert service.get(not_conf_resp.json()["subagent_id"]).agent_type == AgentType.CLAUDE

    # 5d: When all automatic fallback providers are authoritatively over/not_configured,
    # omitted-provider delegation returns 503 instead of resurrecting an unusable provider,
    # Explicit selection bypasses reserve protection, but not a hard quota limit.
    async def fake_quota_all_ineligible():
        return {
            "codex": ProviderQuota(
                provider="codex",
                available=True,
                state="over",
                stale=False,
                limits=[
                    QuotaLimit(scope="5h", label="5-hour limit", state="over", used_percent=100)
                ],
            ),
            "claude": ProviderQuota(
                provider="claude",
                available=True,
                state="over",
                stale=False,
                limits=[
                    QuotaLimit(scope="5h", label="5-hour limit", state="over", used_percent=100)
                ],
            ),
            "cursor": ProviderQuota(
                provider="cursor",
                available=False,
                state="not_configured",
                stale=False,
            ),
        }

    monkeypatch.setattr(cross_reviewer, "read_cached_quota_map", fake_quota_all_ineligible)
    no_eligible_resp = await client.post(
        "/api/subagents",
        json={
            "prompt": "all automatic providers ineligible",
            "cwd": str(tmp_path),
            "keep": True,
        },
    )
    assert no_eligible_resp.status_code == 503
    assert "No eligible subagent provider" in no_eligible_resp.json()["detail"]

    explicit_when_over_resp = await client.post(
        "/api/subagents",
        json={
            "agent_type": "codex",
            "prompt": "explicit caller choice still honored",
            "cwd": str(tmp_path),
            "keep": True,
        },
    )
    assert explicit_when_over_resp.status_code == 503, explicit_when_over_resp.text
    assert "quota-exhausted" in explicit_when_over_resp.json()["detail"]


async def test_integrated_saved_settings_to_cli_delegation_and_cross_review(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Integrated unmocked settings -> CLI delegation & cross-review check.

    Writes shared subagent priority via PUT /api/subagents/settings, then drives:
    1) `claude-hub agent run` (through CliRunner -> HubClient -> FastAPI -> SubagentService)
       with omitted --provider, explicit --provider, and explicit --provider/--model/--effort.
    2) `run_subagent_strict_review` (through real read_cross_review_settings ->
       select_cross_reviewer_candidates -> SubagentService).
    Only the downstream Chat tab/provider turn execution is faked by FakeChats.
    """
    from click.testing import CliRunner
    from starlette.testclient import TestClient

    from claude_hub.api import goal_runs as goal_runs_api
    from claude_hub.cli import main as cli_main
    from claude_hub.cli.client import HubClient
    from claude_hub.cli.commands import subagents as subagent_commands
    from claude_hub.cli.main import cli
    from claude_hub.models.goal_run import GoalRun
    from claude_hub.services import cross_review_settings, cross_reviewer
    from claude_hub.services.goal_run import strict_review as sr
    from claude_hub.services.ttyd_manager import ttyd_manager

    monkeypatch.setattr(cross_review_settings, "resolve_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(
        cross_reviewer, "read_cached_quota_map", lambda: asyncio.sleep(0, result={})
    )
    monkeypatch.setattr(sr, "read_cached_quota_map", lambda: asyncio.sleep(0, result={}))

    chats = FakeChats()
    parent_tab = chats.add_tab("parent-tab", cwd=str(tmp_path)).model_copy(
        update={
            "agent_type": AgentType.CURSOR,
            "env": {"CURSOR_MODEL": "gemini-4-neon-xhigh"},
        }
    )
    chats.tabs["parent-tab"] = parent_tab
    monkeypatch.setattr(ttyd_manager, "get_tab", lambda tab_id: chats.tabs.get(tab_id))

    async def fake_behavior(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await asyncio.sleep(0)
        if "<goal-review>" in text:
            return '<goal-review>{"verdict":"PASS","summary":"integrated review pass","findings":[]}</goal-review>'
        return "CLI_DELEGATED_OK"

    chats.behavior = fake_behavior
    service = SubagentService(
        tmp_path / "subagents.json", chats.runtime(), archive_grace_seconds=10
    )
    monkeypatch.setattr(subagents_api, "get_subagent_service", lambda: service)
    monkeypatch.setattr(subagents_service, "get_subagent_service", lambda: service)

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(app):
        await service.start()
        try:
            yield
        finally:
            await service.stop()

    app = FastAPI(lifespan=lifespan)
    app.include_router(subagents_api.router)
    app.include_router(goal_runs_api.router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="local", name="Local", email="local@example.test"
    )

    with TestClient(app) as sync_client:
        # Save shared subagent priority via the real HTTP settings endpoint.
        put_res = sync_client.put(
            "/api/subagents/settings",
            json={
                "preferred_candidates": [
                    {"provider": "codex", "model": "gpt-5.4", "effort": "high"},
                    {"provider": "claude", "model": "opus", "effort": None},
                ],
                "push_remote_branch": False,
            },
        )
        assert put_res.status_code == 200, put_res.text

        class _TestClientTransport(httpx.BaseTransport):
            def handle_request(self, request: httpx.Request) -> httpx.Response:
                res = sync_client.request(
                    request.method,
                    str(request.url.raw_path, "ascii"),
                    content=request.content,
                    headers=dict(request.headers),
                )
                return httpx.Response(
                    status_code=res.status_code,
                    headers=dict(res.headers),
                    content=res.content,
                    request=request,
                )

        monkeypatch.setattr(
            cli_main,
            "get_client",
            lambda ctx: HubClient(base_url="http://testserver", transport=_TestClientTransport()),
        )
        monkeypatch.setattr(subagent_commands.time, "sleep", lambda seconds: None)
        monkeypatch.setenv("CLAUDE_HUB_CONFIG", str(tmp_path / "missing.toml"))
        monkeypatch.setenv("CLAUDE_HUB_TAB_ID", parent_tab.id)
        monkeypatch.delenv("CLAUDE_HUB_SUBAGENT_ID", raising=False)
        monkeypatch.chdir(tmp_path)

        runner = CliRunner()
        # (a) CLI `agent run` without --provider uses #1 saved priority (codex / gpt-5.4 / high).
        r1 = runner.invoke(cli, ["agent", "run", "--prompt", "default delegation"])
        assert r1.exit_code == 0, r1.output
        assert r1.stdout == "CLI_DELEGATED_OK\n"
        assert chats.create_calls[-1]["agent_type"] == AgentType.CODEX
        assert chats.create_calls[-1]["env"]["CODEX_MODEL"] == "gpt-5.4"
        assert chats.create_calls[-1]["env"]["CODEX_REASONING_EFFORT"] == "high"

        # (b) CLI `agent run --provider claude` preserves provider and fills saved model `opus`.
        r2 = runner.invoke(
            cli,
            [
                "agent",
                "run",
                "--provider",
                "claude",
                "--prompt",
                "claude delegation",
            ],
        )
        assert r2.exit_code == 0, r2.output
        assert chats.create_calls[-1]["agent_type"] == AgentType.CLAUDE
        assert chats.create_calls[-1]["env"]["ANTHROPIC_MODEL"] == "opus"

        # (c) CLI `agent run --provider codex --model custom-m --effort low` preserves all explicit flags.
        r3 = runner.invoke(
            cli,
            [
                "agent",
                "run",
                "--provider",
                "codex",
                "--model",
                "custom-m",
                "--effort",
                "low",
                "--prompt",
                "explicit delegation",
            ],
        )
        assert r3.exit_code == 0, r3.output
        assert chats.create_calls[-1]["agent_type"] == AgentType.CODEX
        assert chats.create_calls[-1]["env"]["CODEX_MODEL"] == "custom-m"
        assert chats.create_calls[-1]["env"]["CODEX_REASONING_EFFORT"] == "low"

        # (d) Cross-review uses the exact same saved settings file via unmocked selection & SubagentService.
        goal = GoalRun(
            tab_id=parent_tab.id,
            objective="Review changes",
            strict_review=True,
            strict_review_preset="cross_review_slim",
        )
        assert sync_client.portal is not None
        outcome = sync_client.portal.call(
            sr.run_subagent_strict_review, goal, "Worker finished.", 1
        )
        assert outcome.verdict == "PASS"
        assert outcome.reviewer_provider == "codex"
        assert outcome.reviewer_model == "gpt-5.4"
        assert chats.create_calls[-1]["agent_type"] == AgentType.CODEX
        assert chats.create_calls[-1]["env"]["CODEX_MODEL"] == "gpt-5.4"
        assert chats.create_calls[-1]["env"]["CODEX_REASONING_EFFORT"] == "high"


@pytest.mark.parametrize(
    ("policy", "collected", "busy", "expected"),
    [
        ("always", True, True, "queued"),
        ("always", False, False, "queued"),
        ("auto", True, True, "skipped"),
        ("auto", True, False, "queued"),  # background shell printed after parent ended
        ("auto", False, True, "queued"),  # inbox queues behind the active parent turn
        ("auto", False, False, "queued"),
        ("never", False, False, "skipped"),
    ],
)
async def test_parent_wakeup_policy(env, policy, collected, busy, expected) -> None:
    from unittest.mock import AsyncMock

    chats, service, client, path = env
    notify = AsyncMock(return_value="parent-message")
    service.runtime.notify_parent_tab = notify
    service.runtime.is_tab_busy = AsyncMock(return_value=busy)
    # Gate the grace period on a real caller-collection result, not scheduling luck.
    gate = asyncio.Event()

    async def parent_busy(tab_id):
        await gate.wait()
        return busy

    service.runtime.is_tab_busy = parent_busy
    service.notify_grace_seconds = 0
    response = await client.post(
        "/api/subagents", json=_body(path, notify_parent=policy, keep=True)
    )
    data = response.json()
    record = service.get(data["subagent_id"])
    turn = record.turns[0]
    assert service.has_running_for_parent("parent")
    assert not service.has_running_for_parent("other")
    await service.wait_turn(record.id, turn.turn_id, 5, collect=collected)
    gate.set()
    await _eventually(lambda: turn.parent_notify_status == expected)
    assert (turn.caller_collected_at is not None) == collected
    assert not service.has_running_for_parent("parent")
    if expected == "queued":
        notify.assert_awaited_once()
        args = notify.await_args
        assert args is not None
        assert args.args == ("parent",)
        assert args.kwargs["call_id"] == f"subagent-result:{record.id}:{turn.turn_id}"
        assert "[Hub Sub-agent Result]" in args.kwargs["message"]
        assert "Status: completed" in args.kwargs["message"]
        assert "ANSWER:" in args.kwargs["message"]
        assert turn.parent_notify_message_id == "parent-message"
        assert turn.parent_notified_at is not None
    else:
        notify.assert_not_awaited()
    summary = (await client.get("/api/subagents")).json()[0]
    assert summary["notify_parent"] == policy
    assert summary["last_caller_collected"] == collected
    assert summary["parent_notify_status"] == expected


@pytest.mark.parametrize("status", ["failed", "timeout", "cancelled"])
async def test_always_notifies_failures_but_never_cancellation(env, status) -> None:
    from unittest.mock import AsyncMock

    chats, service, client, path = env
    started = asyncio.Event()

    async def behavior(*args):
        started.set()
        if status == "failed":
            raise RuntimeError("Provider exploded")
        if status == "timeout":
            raise TimeoutError()
        await asyncio.Event().wait()
        return ""

    chats.behavior = behavior
    notify = AsyncMock(return_value="receipt")
    service.runtime.notify_parent_tab = notify
    result = (
        await client.post("/api/subagents", json=_body(path, notify_parent="always", keep=True))
    ).json()
    await started.wait()
    if status == "cancelled":
        await service.cancel(result["subagent_id"])
    record, turn = await service.wait_turn(result["subagent_id"], result["turn_id"], 5)
    assert turn.status.value == status
    if status == "cancelled":
        assert turn.parent_notify_status is None
        notify.assert_not_awaited()
    else:
        await _eventually(lambda: turn.parent_notify_status == "queued")
        assert notify.await_args is not None
        assert f"Status: {status}" in notify.await_args.kwargs["message"]
        assert turn.error in notify.await_args.kwargs["message"]
    assert not service.has_running_for_parent("parent")


async def test_subagent_prune_retains_lineage_archive(env) -> None:
    """Closed subagents evicted by _prune() retain their parent/child/task lineage in lineage_archive."""
    from datetime import datetime, timedelta, timezone

    from claude_hub.services.local_storage import read_document

    _chats, service, client, path = env
    resp = await client.post("/api/subagents", json=_body(path, keep=False))
    assert resp.status_code == 201
    sa_id = resp.json()["subagent_id"]
    record = service.get(sa_id)
    await service.wait_turn(sa_id, record.turns[0].turn_id, 5)
    await _eventually(lambda: record.closed)

    # Backdate closed_at past retention window and trigger _prune() + _save()
    record.closed_at = datetime.now(timezone.utc) - timedelta(days=30)
    service._prune()
    await service._save()

    assert sa_id not in service._subagents
    assert sa_id in service._archived_lineage
    arch_entry = service._archived_lineage[sa_id]
    assert arch_entry["id"] == sa_id
    assert arch_entry["tab_id"] == record.tab_id
    assert arch_entry["parent_tab_id"] == "parent"

    raw_doc = read_document(service.path)
    assert isinstance(raw_doc, dict)
    assert sa_id in (raw_doc.get("archived_lineage") or {})


async def test_manual_notification_and_terminal_receipts(env) -> None:
    from unittest.mock import AsyncMock

    _, service, client, path = env
    notify = AsyncMock(side_effect=["message-1", "message-2", "message-3"])
    service.runtime.notify_parent_tab = notify
    data = (
        await client.post("/api/subagents", json=_body(path, notify_parent="never", keep=True))
    ).json()
    record, turn = await service.wait_turn(data["subagent_id"], data["turn_id"], 5)
    await _eventually(lambda: turn.parent_notify_status == "skipped")
    url = f"/api/subagents/{record.id}/notify-parent"
    response = await client.post(url, params={"turn_id": turn.turn_id})
    assert response.status_code == 200
    assert response.json()["parent_notify_status"] == "queued"
    assert notify.await_args is not None
    assert notify.await_args.kwargs["call_id"].startswith("subagent-result-manual:")
    # A duplicate click while queued does not start a second parent turn.
    await client.post(url)
    assert notify.await_count == 1
    service.observe_parent_notification_terminal("message-1", "completed")
    assert turn.parent_notify_status == "delivered"
    await client.post(url)
    assert notify.await_count == 2
    service.observe_parent_notification_terminal("message-1", "failed", "stale receipt")
    assert turn.parent_notify_status == "queued"
    service.observe_parent_notification_terminal("message-2", "failed", "provider failed")
    assert turn.parent_notify_status == "failed"
    assert turn.parent_notify_error == "provider failed"
    await client.post(url)
    service.observe_parent_notification_terminal("message-3", "cancelled")
    assert turn.parent_notify_status == "skipped"
    assert turn.parent_notify_error is None
    assert (await client.post(url, params={"turn_id": "missing"})).status_code == 404
    assert (await client.post("/api/subagents/missing/notify-parent")).status_code == 404


async def test_manual_notification_rejects_running_and_unparented(env) -> None:
    chats, service, client, path = env
    gate = asyncio.Event()

    async def behavior(*args):
        await gate.wait()
        return "done"

    chats.behavior = behavior
    data = (await client.post("/api/subagents", json=_body(path, keep=True))).json()
    url = f"/api/subagents/{data['subagent_id']}/notify-parent"
    response = await client.post(url)
    assert response.status_code == 409
    assert response.json()["detail"] == "Subagent turn is still running"
    gate.set()
    record, _ = await service.wait_turn(data["subagent_id"], data["turn_id"], 5)
    record.parent_tab_id = None
    response = await client.post(url)
    assert response.status_code == 409
    assert response.json()["detail"] == "Subagent has no parent Chat"


@pytest.mark.parametrize(
    ("error_status", "expected"),
    [(404, "skipped"), (409, "skipped"), (429, "failed"), (503, "failed")],
)
async def test_notification_enqueue_failures_do_not_fail_child(env, error_status, expected) -> None:
    from unittest.mock import AsyncMock

    from claude_hub.services.chat_message_inbox import InboxError

    _, service, client, path = env
    service.runtime.notify_parent_tab = AsyncMock(
        side_effect=InboxError(error_status, "unavailable")
    )
    data = (await client.post("/api/subagents", json=_body(path, notify_parent="always"))).json()
    record, turn = await service.wait_turn(data["subagent_id"], data["turn_id"], 5)
    await _eventually(lambda: turn.parent_notify_status == expected and record.closed)
    assert turn.status.value == "completed"
    assert turn.parent_notify_error == "unavailable"


async def test_notify_policy_inheritance_legacy_load_and_bounded_message(env) -> None:
    from claude_hub.models.subagent import SubagentCreate, SubagentTurnCreate

    _, service, _, path = env
    record, first = await service.create(
        SubagentCreate(**_body(path, keep=True, notify_parent="never"))
    )
    await service.wait_turn(record.id, first.turn_id, 5)
    _, second = await service.send(record.id, SubagentTurnCreate(prompt="follow up"))
    assert second.notify_parent == "never"
    await service.wait_turn(record.id, second.turn_id, 5)
    _, third = await service.send(
        record.id, SubagentTurnCreate(prompt="override", notify_parent="always")
    )
    assert third.notify_parent == "always"
    await service.wait_turn(record.id, third.turn_id, 5)
    # Legacy persisted rows have neither per-agent nor per-turn notification fields.
    legacy = record.model_dump(mode="json")
    legacy.pop("notify_parent")
    for turn in legacy["turns"]:
        for key in list(turn):
            if key.startswith("parent_not") or key in {
                "notify_parent",
                "caller_collected_at",
            }:
                turn.pop(key)
    legacy_path = path / "legacy-subagents.json"
    write_document(legacy_path, {"version": 1, "subagents": {record.id: legacy}})
    restored = SubagentService(legacy_path, service.runtime)
    restored._load()
    loaded = restored.get(record.id)
    assert loaded.notify_parent == "auto"
    assert loaded.turns[0].notify_parent == "auto"
    assert loaded.turns[0].caller_collected_at is None
    assert loaded.turns[0].parent_notify_status is None
    loaded.turns[0].final_text = "😀" * 64_000
    text = subagents_service.format_parent_wakeup_message(loaded, loaded.turns[0])
    assert len(text.encode()) < 65536
    assert f"claude-hub agent result {record.id}" in text


@pytest.mark.parametrize("policy", ["always", "auto"])
async def test_auto_notification_uses_real_inbox_fifo_and_terminal_observer(
    env, monkeypatch, policy
) -> None:
    from claude_hub.api.routes.agent_stream import messages
    from claude_hub.models.chat_message import ChatMessageCreate
    from claude_hub.services.chat_message_inbox import (
        ChatMessageInbox,
        InboxEvidence,
        InboxTarget,
    )

    _, service, client, path = env
    delivered = []

    async def submit(item, before_delivery):
        before_delivery()
        delivered.append(item)

    async def evidence(item):
        return InboxEvidence("absent")

    inbox = ChatMessageInbox(path / "inbox.json", lambda tab: InboxTarget("inc"), submit, evidence)
    monkeypatch.setattr(messages, "_inbox", inbox)

    async def notify(tab_id, **kwargs):
        return (await messages.get_inbox().enqueue_subagent_result(tab_id, **kwargs)).message_id

    service.runtime.notify_parent_tab = notify
    service.notify_grace_seconds = 0.05
    await inbox.enqueue(
        "parent", "local", "Local", ChatMessageCreate(message="first", call_id="first")
    )
    await inbox.pump("parent")
    assert len(delivered) == 1
    data = (await client.post("/api/subagents", json=_body(path, notify_parent=policy))).json()
    record, turn = await service.wait_turn(data["subagent_id"], data["turn_id"], 5)
    await _eventually(lambda: turn.parent_notify_status == "queued" and record.closed)
    # A non-kept child's automatic archival does not discard its queued result,
    # and a finished child may join the still-live turn instead of waiting for
    # that turn's completion.
    await inbox.pump("parent")
    assert len(delivered) == 2
    assert delivered[-1].kind == "subagent_result"
    assert delivered[-1].turn_metadata["hub_message"]["subagent_id"] == record.id
    await inbox.completed("parent", delivered[-1].turn_id, "completed")
    assert turn.parent_notify_status == "delivered"
    await inbox.stop()


@pytest.mark.parametrize("parent_state", ["missing", "archived", "terminal", "native"])
async def test_default_runtime_parent_validation_and_enqueue(
    env, monkeypatch, parent_state
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from claude_hub.api import agent_stream
    from claude_hub.api.routes.agent_stream import messages
    from claude_hub.services import ttyd_manager

    chats, _, _, _ = env
    parent = chats.tabs["parent"]
    if parent_state == "archived":
        parent = parent.model_copy(update={"archived": True})
    elif parent_state == "terminal":
        parent = parent.model_copy(update={"session_kind": SessionKind.TERMINAL})
    monkeypatch.setattr(
        ttyd_manager, "get_tab", lambda _: None if parent_state == "missing" else parent
    )
    monkeypatch.setattr(agent_stream, "_terminal_tab_stream_session", lambda _: SimpleNamespace())
    monkeypatch.setattr(agent_stream, "_is_chat_native", lambda _: parent_state == "native")
    enqueue = AsyncMock(return_value=SimpleNamespace(message_id="receipt"))
    monkeypatch.setattr(
        messages, "get_inbox", lambda: SimpleNamespace(enqueue_subagent_result=enqueue)
    )
    runtime = subagents_service._default_runtime()
    assert runtime.notify_parent_tab is not None
    kwargs = dict(
        subagent_id="sa",
        subagent_name="name",
        turn_id="turn",
        source_tab_id="child",
        call_id="call",
        message="answer",
        label="result",
    )
    if parent_state == "native":
        assert await runtime.notify_parent_tab("parent", **kwargs) == "receipt"
        enqueue.assert_awaited_once_with("parent", **kwargs)
    else:
        with pytest.raises(subagents_service.SubagentError) as exc:
            await runtime.notify_parent_tab("parent", **kwargs)
        assert exc.value.status == (404 if parent_state == "missing" else 409)
        enqueue.assert_not_awaited()


async def test_default_runtime_busy_probe_never_spawns_runtime(monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from claude_hub.api import agent_stream

    runtime = subagents_service._default_runtime()
    monkeypatch.setattr(agent_stream, "_terminal_tab_stream_session", lambda _: None)
    assert not await runtime.is_tab_busy("missing")
    monkeypatch.setattr(
        agent_stream,
        "_terminal_tab_stream_session",
        lambda _: SimpleNamespace(id="parent"),
    )
    monkeypatch.setattr(agent_stream, "_tab_tailer_manager", None)
    assert not await runtime.is_tab_busy("cold")
    manager = SimpleNamespace(
        get_tailer=lambda _: SimpleNamespace(native_transport=object()),
        turn_in_flight=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(agent_stream, "_tab_tailer_manager", manager)
    assert await runtime.is_tab_busy("parent")
    manager.turn_in_flight.assert_awaited_once()


async def test_restart_reconciles_pending_parent_notification(env) -> None:
    from claude_hub.models.subagent import SubagentCreate

    chats, service1, _, path = env
    record, turn = await service1.create(
        SubagentCreate(**_body(path, keep=True, notify_parent="never"))
    )
    await service1.wait_turn(record.id, turn.turn_id, 5)
    turn.parent_notify_status = "pending"
    await service1._save()

    service2 = SubagentService(service1.path, chats.runtime())
    await service2.start()
    reloaded = service2.get(record.id)
    assert reloaded.turns[0].parent_notify_status == "failed"
    assert reloaded.turns[0].parent_notify_error
    await service2.stop()


async def test_manual_notify_parent_propagates_delivery_error(env) -> None:
    from unittest.mock import AsyncMock

    _, service, client, path = env
    data = (await client.post("/api/subagents", json=_body(path, notify_parent="never"))).json()
    await service.wait_turn(data["subagent_id"], data["turn_id"], 5)
    service.runtime.notify_parent_tab = AsyncMock(
        side_effect=subagents_service.SubagentError(503, "Inbox unavailable")
    )
    response = await client.post(f"/api/subagents/{data['subagent_id']}/notify-parent")
    assert response.status_code == 503
    assert "Inbox unavailable" in response.json()["detail"]
    turn = service.get(data["subagent_id"]).turns[0]
    assert turn.parent_notify_status == "failed"
    assert turn.parent_notify_error == "Inbox unavailable"


async def test_multiple_subagents_coalesce_in_inbox_and_sync_live_sibling_status(
    env, monkeypatch
) -> None:
    from claude_hub.api.routes.agent_stream import messages
    from claude_hub.models.chat_message import ChatMessageCreate
    from claude_hub.services.chat_message_inbox import (
        ChatMessageInbox,
        InboxEvidence,
        InboxTarget,
    )
    from claude_hub.services.subagent_parent_notify import refresh_subagent_wakeup_message

    chats, service, client, path = env
    delivered = []
    hold_third = asyncio.Event()

    async def behavior(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        if "quota-fail" in text:
            raise RuntimeError("MASO run failed: Daily quota reached. Resets at 00:00 (UTC+8).")
        if "slow-running" in text:
            await hold_third.wait()
            return "third done"
        return "review pass"

    chats.behavior = behavior

    async def submit(item, before_delivery):
        before_delivery()
        refreshed = refresh_subagent_wakeup_message(item.tab_id, item.turn_metadata, item.message)
        delivered.append(item.model_copy(update={"message": refreshed}))

    async def evidence(item):
        return InboxEvidence("absent")

    inbox = ChatMessageInbox(
        path / "inbox-coalesce.json",
        lambda tab: InboxTarget("inc"),
        submit,
        evidence,
    )
    monkeypatch.setattr(messages, "_inbox", inbox)

    async def notify(tab_id, **kwargs):
        return (await messages.get_inbox().enqueue_subagent_result(tab_id, **kwargs)).message_id

    service.runtime.notify_parent_tab = notify
    first = await inbox.enqueue(
        "parent", "local", "Local", ChatMessageCreate(message="first", call_id="first")
    )
    await inbox.pump("parent")
    assert len(delivered) == 1

    # Spawn 3 background subagents while the parent Chat is busy on `first`.
    s1 = (
        await client.post(
            "/api/subagents",
            json={
                **_body(path, notify_parent="always", keep=True),
                "prompt": "quota-fail",
                "name": "MASO Reviewer",
            },
        )
    ).json()
    s2 = (
        await client.post(
            "/api/subagents",
            json={
                **_body(path, notify_parent="always", keep=True),
                "prompt": "fast-ok",
                "name": "Cursor Reviewer",
            },
        )
    ).json()
    s3 = (
        await client.post(
            "/api/subagents",
            json={
                **_body(path, notify_parent="always", keep=True),
                "prompt": "slow-running",
                "name": "Bench Runner",
            },
        )
    ).json()

    r1, t1 = await service.wait_turn(s1["subagent_id"], s1["turn_id"], 5)
    r2, t2 = await service.wait_turn(s2["subagent_id"], s2["turn_id"], 5)
    assert t1.status.value == "failed"
    assert t2.status.value == "completed"
    await _eventually(
        lambda: t1.parent_notify_status == "queued" and t2.parent_notify_status == "queued"
    )
    # Both completed/failed subagents coalesce into the same unsent inbox envelope.
    assert t1.parent_notify_message_id == t2.parent_notify_message_id
    pending_subagent_msgs = [
        m for m in inbox.messages.values() if m.kind == "subagent_result" and m.blocks_queue
    ]
    assert len(pending_subagent_msgs) == 1
    assert "Sub-agent results (2)" in (pending_subagent_msgs[0].label or "")

    # SubagentSummary exposes the failure summary even when final_text is None.
    summaries = {row["id"]: row for row in (await client.get("/api/subagents")).json()}
    assert "Daily quota reached" in (summaries[r1.id]["last_summary"] or "")
    assert "Daily quota reached" in (summaries[r1.id]["last_error"] or "")

    # Completing the parent's active turn dispatches ONE consolidated wakeup turn
    # that includes both subagents' results AND the live status of still-running s3.
    await inbox.completed("parent", first.turn_id, "completed")
    await inbox.pump("parent")
    assert len(delivered) == 2
    wakeup = delivered[-1]
    assert "[Hub Sub-agent Results (2)]" in wakeup.message
    assert "MASO run failed: Daily quota reached" in wakeup.message
    assert "review pass" in wakeup.message
    assert "[Parent Sub-agents Status]" in wakeup.message
    assert f"Still running (1): {s3['subagent_id']}" in wakeup.message

    # Completing the single coalesced wakeup marks BOTH turns delivered.
    await inbox.completed("parent", wakeup.turn_id, "completed")
    assert t1.parent_notify_status == "delivered"
    assert t2.parent_notify_status == "delivered"

    hold_third.set()
    await service.wait_turn(s3["subagent_id"], s3["turn_id"], 5)
    await inbox.stop()


async def test_caller_collection_retires_unsent_inbox_notifications_and_avoids_stale_turns(
    env, monkeypatch
) -> None:
    from claude_hub.api.routes.agent_stream import messages
    from claude_hub.models.chat_message import ChatMessageCreate
    from claude_hub.services.chat_message_inbox import (
        ChatMessageInbox,
        InboxEvidence,
        InboxTarget,
    )

    _, service, client, path = env
    delivered = []

    async def submit(item, before_delivery):
        before_delivery()
        delivered.append(item)

    async def evidence(item):
        return InboxEvidence("absent")

    inbox = ChatMessageInbox(
        path / "inbox-retire.json",
        lambda tab: InboxTarget("inc"),
        submit,
        evidence,
    )
    monkeypatch.setattr(messages, "_inbox", inbox)

    async def notify(tab_id, **kwargs):
        return (await messages.get_inbox().enqueue_subagent_result(tab_id, **kwargs)).message_id

    service.runtime.notify_parent_tab = notify
    first = await inbox.enqueue(
        "parent", "local", "Local", ChatMessageCreate(message="first", call_id="first")
    )
    await inbox.pump("parent")

    s1 = (
        await client.post(
            "/api/subagents",
            json={**_body(path, notify_parent="always", keep=True), "name": "Worker 1"},
        )
    ).json()
    s2 = (
        await client.post(
            "/api/subagents",
            json={**_body(path, notify_parent="always", keep=True), "name": "Worker 2"},
        )
    ).json()
    _, t1 = await service.wait_turn(s1["subagent_id"], s1["turn_id"], 5)
    _, t2 = await service.wait_turn(s2["subagent_id"], s2["turn_id"], 5)
    await _eventually(
        lambda: t1.parent_notify_status == "queued" and t2.parent_notify_status == "queued"
    )
    shared_msg_id = t1.parent_notify_message_id
    assert shared_msg_id == t2.parent_notify_message_id

    # Parent collects s1 via `GET /api/subagents/{id}/turns/latest` (like `claude-hub agent result`):
    # s1 is removed from the coalesced inbox message and marked skipped, while s2 stays queued,
    # and any stale `[Parent Sub-agents Status]` block referencing s2 is stripped when s2 is the sole entry.
    res1 = await client.get(f"/api/subagents/{s1['subagent_id']}/turns/latest")
    assert res1.status_code == 200
    assert t1.parent_notify_status == "skipped"
    assert t1.parent_notify_message_id is None
    assert t2.parent_notify_status == "queued"
    assert inbox.messages[shared_msg_id].state == "queued"
    assert s1["subagent_id"] not in inbox.messages[shared_msg_id].message
    assert "[Parent Sub-agents Status]" not in inbox.messages[shared_msg_id].message

    # Parent also collects s2 before the parent turn finishes: the inbox envelope is retired
    # completely and no obsolete wakeup turn is dispatched when `first` completes.
    res2 = await client.get(f"/api/subagents/{s2['subagent_id']}/turns/{s2['turn_id']}")
    assert res2.status_code == 200
    assert t2.parent_notify_status == "skipped"
    assert inbox.messages[shared_msg_id].state == "cancelled"

    # Also verify `claude-hub agent result <id> --wait` pattern: initial `wait=0` poll while
    # running followed by a `wait>0` poll on `/turns/{turn_id}` retires the notification.
    gate3 = asyncio.Event()

    async def slow3(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await gate3.wait()
        return "worker 3 done"

    env[0].behavior = slow3
    s3 = (
        await client.post(
            "/api/subagents",
            json={**_body(path, notify_parent="always", keep=True), "name": "Worker 3"},
        )
    ).json()
    poll0 = await client.get(f"/api/subagents/{s3['subagent_id']}/turns/latest")
    assert poll0.status_code == 200 and poll0.json()["status"] == "running"
    gate3.set()
    poll_wait = await client.get(
        f"/api/subagents/{s3['subagent_id']}/turns/{s3['turn_id']}", params={"wait": 5}
    )
    assert poll_wait.status_code == 200 and poll_wait.json()["status"] == "completed"
    t3 = service.get(s3["subagent_id"]).turns[0]
    await _eventually(lambda: t3.parent_notify_status == "skipped")

    await inbox.completed("parent", first.turn_id, "completed")
    await inbox.pump("parent")
    assert len(delivered) == 1
    await inbox.stop()


async def test_accepted_wakeup_cancelled_or_failed_in_parent_and_legacy_healed(
    env, monkeypatch
) -> None:
    from claude_hub.api.routes.agent_stream import messages
    from claude_hub.services.chat_message_inbox import (
        ChatMessageInbox,
        InboxEvidence,
        InboxTarget,
    )

    chats, service, client, path = env
    delivered = []

    async def submit(item, before_delivery):
        before_delivery()
        delivered.append(item)

    async def evidence(item):
        return InboxEvidence("absent")

    inbox = ChatMessageInbox(
        path / "inbox-parent-stop.json",
        lambda tab: InboxTarget("inc"),
        submit,
        evidence,
    )
    monkeypatch.setattr(messages, "_inbox", inbox)

    async def notify(tab_id, **kwargs):
        return (await messages.get_inbox().enqueue_subagent_result(tab_id, **kwargs)).message_id

    service.runtime.notify_parent_tab = notify

    # 1. Parent wakeup turn starts (accepted) and user cancels/steers the parent turn:
    # must become `skipped` (not `failed`).
    s1 = (
        await client.post("/api/subagents", json=_body(path, notify_parent="always", keep=True))
    ).json()
    _, t1 = await service.wait_turn(s1["subagent_id"], s1["turn_id"], 5)
    await _eventually(lambda: t1.parent_notify_status == "queued")
    await inbox.pump("parent")
    assert len(delivered) == 1
    await inbox.completed("parent", delivered[-1].turn_id, "cancelled")
    assert t1.parent_notify_status == "skipped"
    assert t1.parent_notify_error is None

    # 2. Parent wakeup turn starts (accepted) and the parent turn itself ends with `failed`:
    # the wakeup prompt was already delivered into the parent Chat, so notify status is `delivered`.
    s2 = (
        await client.post("/api/subagents", json=_body(path, notify_parent="always", keep=True))
    ).json()
    _, t2 = await service.wait_turn(s2["subagent_id"], s2["turn_id"], 5)
    await _eventually(lambda: t2.parent_notify_status == "queued")
    await inbox.pump("parent")
    assert len(delivered) == 2
    await inbox.completed("parent", delivered[-1].turn_id, "failed")
    assert t2.parent_notify_status == "delivered"
    assert t2.parent_notify_error is None

    # 3. Persisted legacy `Parent notification cancelled` failure is healed on service start.
    t2.parent_notify_status = "failed"
    t2.parent_notify_error = "Parent notification cancelled"
    await service._save()
    restarted = SubagentService(service.path, chats.runtime())
    await restarted.start()
    healed = restarted.get(s2["subagent_id"]).turns[0]
    assert healed.parent_notify_status == "skipped"
    assert healed.parent_notify_error is None
    await restarted.stop()
    await inbox.stop()


async def test_inbox_subagent_result_same_turn_reentry_and_reconcile_failed_proof(
    env, monkeypatch
) -> None:
    from claude_hub.api.routes.agent_stream import messages
    from claude_hub.services.chat_message_inbox import (
        ChatMessageInbox,
        InboxEvidence,
        InboxTarget,
    )

    _, service, client, path = env
    proof_state = "absent"

    async def submit(item, before_delivery):
        before_delivery()

    async def evidence(item):
        return InboxEvidence(proof_state)  # type: ignore[arg-type]

    inbox = ChatMessageInbox(
        path / "inbox-p2-edges.json",
        lambda tab: InboxTarget("inc"),
        submit,
        evidence,
    )
    monkeypatch.setattr(messages, "_inbox", inbox)

    async def notify(tab_id, **kwargs):
        return (await messages.get_inbox().enqueue_subagent_result(tab_id, **kwargs)).message_id

    service.runtime.notify_parent_tab = notify

    # 1. P2-1: Same (subagent_id, turn_id) re-entering enqueue_subagent_result with a new call_id
    # (e.g. after crash recovery) returns the existing receipt without creating a duplicate envelope.
    r1 = await inbox.enqueue_subagent_result(
        "parent",
        subagent_id="sa-dup",
        subagent_name="Worker Dup",
        turn_id="turn-dup-1",
        source_tab_id="sub-tab-dup",
        call_id="subagent-result:sa-dup:turn-dup-1:attempt-1",
        message="Result body",
        label="Sub-agent result: Worker Dup",
    )
    r2 = await inbox.enqueue_subagent_result(
        "parent",
        subagent_id="sa-dup",
        subagent_name="Worker Dup",
        turn_id="turn-dup-1",
        source_tab_id="sub-tab-dup",
        call_id="subagent-result:sa-dup:turn-dup-1:attempt-2",
        message="Result body",
        label="Sub-agent result: Worker Dup",
    )
    assert r2.message_id == r1.message_id
    assert len(inbox.messages) == 1
    await inbox.cancel("parent", r1.message_id, "subagent")

    # 2. P2-2: reconcile() on an accepted subagent_result whose parent turn ended with
    # proof.state == "failed" converges to "completed" (and subagent notify status "delivered"),
    # matching completed().
    s1 = (
        await client.post("/api/subagents", json=_body(path, notify_parent="always", keep=True))
    ).json()
    _, t1 = await service.wait_turn(s1["subagent_id"], s1["turn_id"], 5)
    await _eventually(lambda: t1.parent_notify_status == "queued")
    await inbox.pump("parent")
    msg_id = t1.parent_notify_message_id
    assert msg_id is not None
    assert inbox.messages[msg_id].state == "accepted"
    assert inbox.messages[msg_id].submission_started is True

    proof_state = "failed"
    await inbox.reconcile()
    assert inbox.messages[msg_id].state == "completed"
    assert t1.parent_notify_status == "delivered"
    assert t1.parent_notify_error is None
    await inbox.stop()


async def test_user_steer_absorbs_queued_subagent_results_and_syncs_running_siblings(
    env, monkeypatch
) -> None:
    from types import SimpleNamespace

    from claude_hub.api.routes.agent_stream import dispatch as dispatch_module
    from claude_hub.api.routes.agent_stream import messages
    from claude_hub.models import AgentStreamEvent, AgentStreamEventType, ManagedSession
    from claude_hub.services.chat_message_inbox import (
        ChatMessageInbox,
        InboxEvidence,
        InboxTarget,
    )

    chats, service, client, path = env
    delivered_inbox = []

    async def submit(item, before_delivery):
        before_delivery()
        delivered_inbox.append(item)

    async def evidence(item):
        return InboxEvidence("absent")

    inbox = ChatMessageInbox(
        path / "inbox-steer-absorb.json",
        lambda tab: InboxTarget("inc"),
        submit,
        evidence,
    )
    monkeypatch.setattr(messages, "_inbox", inbox)

    async def notify(tab_id, **kwargs):
        return (await messages.get_inbox().enqueue_subagent_result(tab_id, **kwargs)).message_id

    service.runtime.notify_parent_tab = notify

    # Spawn 3 subagents:
    # - s1 completes quickly (queued in inbox)
    # - s2 fails with API quota error (coalesced into the same queued inbox envelope)
    # - s3 stays running while the user steers the parent Chat
    gate3 = asyncio.Event()

    async def mixed_behavior(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        prompt_tail = text.rsplit("\n", 1)[-1]
        if "slow-running" in prompt_tail:
            await gate3.wait()
            return "slow worker finished after steer"
        if "api-crash" in prompt_tail:
            raise RuntimeError("MASO run failed: 429 rate limit exceeded")
        return "fast worker finished before steer"

    chats.behavior = mixed_behavior
    s1 = (
        await client.post(
            "/api/subagents",
            json={
                **_body(path, prompt="fast-done", notify_parent="always", keep=True),
                "name": "Fast Worker",
            },
        )
    ).json()
    s2 = (
        await client.post(
            "/api/subagents",
            json={
                **_body(path, prompt="api-crash", notify_parent="always", keep=True),
                "name": "Quota Worker",
            },
        )
    ).json()
    s3 = (
        await client.post(
            "/api/subagents",
            json={
                **_body(path, prompt="slow-running", notify_parent="always", keep=True),
                "name": "Running Worker",
            },
        )
    ).json()

    _, t1 = await service.wait_turn(s1["subagent_id"], s1["turn_id"], 5)
    _, t2 = await service.wait_turn(s2["subagent_id"], s2["turn_id"], 5)
    await _eventually(
        lambda: t1.parent_notify_status == "queued" and t2.parent_notify_status == "queued"
    )
    coalesced_msg_id = t1.parent_notify_message_id
    assert coalesced_msg_id is not None and coalesced_msg_id == t2.parent_notify_message_id

    # User steers the parent Chat via send_to_native(delivery="steer").
    sent_calls: list[dict[str, Any]] = []

    class FakeManager:
        def get_tailer(self, session_id: str):
            return SimpleNamespace(
                _active_turn_id="parent-turn-1",
                native_transport=SimpleNamespace(
                    supports_active_steering=True,
                    steer_active_turn=lambda text, images=None: True,
                ),
            )

        async def send_message(self, session, text, images, client_turn_id, **kwargs):
            sent_calls.append(
                {
                    "text": text,
                    "visible_text": kwargs.get("visible_text"),
                    "delivery": kwargs.get("delivery"),
                    "client_turn_id": client_turn_id,
                }
            )

    parent_session = SimpleNamespace(
        id="terminal-tab-parent",
        workspace_id="terminal-tabs",
        tab_id="parent",
        agent_type=AgentType.MASO,
    )
    bindings = SimpleNamespace(
        is_chat_native=lambda s: True,
        decode_attachments=lambda atts: ([], []),
        capabilities_for=None,
    )
    monkeypatch.setattr(dispatch_module, "require_tab_input_available", lambda tab_id: None)

    await dispatch_module.send_to_native(
        parent_session,  # type: ignore[arg-type]
        dispatch_module.AgentStreamSendRequest(
            text="Prioritize branch cleanup and report subagent status",
            client_turn_id="steer-turn-2",
            delivery="steer",
        ),
        FakeManager(),  # type: ignore[arg-type]
        bindings,  # type: ignore[arg-type]
    )

    assert len(sent_calls) == 1
    call = sent_calls[0]
    # Visible bubble text stays 100% the clean user steering message:
    assert call["visible_text"] == "Prioritize branch cleanup and report subagent status"
    # Provider-bound prompt includes absorbed subagent results + live running sibling status:
    assert "Prioritize branch cleanup and report subagent status" in call["text"]
    assert "[Hub Sub-agent Results (2)]" in call["text"]
    assert "fast worker finished before steer" in call["text"]
    assert "MASO run failed: 429 rate limit exceeded" in call["text"]
    assert "[Parent Sub-agents Status]" in call["text"]
    assert f"Still running (1): {s3['subagent_id']} (Running Worker)" in call["text"]

    # Queued inbox envelope was absorbed and marked completed -> both subagents show "delivered"
    # and no stale wakeup turn fires when the steered turn finishes!
    assert inbox.messages[coalesced_msg_id].state == "completed"
    assert t1.parent_notify_status == "delivered"
    assert t2.parent_notify_status == "delivered"
    assert t2.parent_notify_error is None

    await inbox.pump("parent")
    assert delivered_inbox == []

    # When the remaining running subagent (s3) later finishes, it still notifies the parent normally.
    gate3.set()
    _, t3 = await service.wait_turn(s3["subagent_id"], s3["turn_id"], 5)
    await _eventually(lambda: t3.parent_notify_status == "queued")
    await inbox.pump("parent")
    assert len(delivered_inbox) == 1
    assert s3["subagent_id"] in delivered_inbox[0].message
    await inbox.stop()


async def test_steer_interrupting_inflight_wakeup_turn_across_active_and_fallback_providers(
    env, monkeypatch
) -> None:
    from types import SimpleNamespace

    from claude_hub.api.routes.agent_stream import dispatch as dispatch_module
    from claude_hub.api.routes.agent_stream import messages
    from claude_hub.models import AgentStreamEvent, AgentStreamEventType, ManagedSession
    from claude_hub.services.chat_message_inbox import (
        ChatMessageInbox,
        InboxEvidence,
        InboxTarget,
    )

    chats, service, client, path = env
    chats.behavior = FakeChats.answer
    delivered_inbox = []

    async def submit(item, before_delivery):
        before_delivery()
        delivered_inbox.append(item)

    async def evidence(item):
        return InboxEvidence("absent")

    inbox = ChatMessageInbox(
        path / "inbox-steer-inflight.json",
        lambda tab: InboxTarget("inc"),
        submit,
        evidence,
    )
    monkeypatch.setattr(messages, "_inbox", inbox)

    async def notify(tab_id, **kwargs):
        return (await messages.get_inbox().enqueue_subagent_result(tab_id, **kwargs)).message_id

    service.runtime.notify_parent_tab = notify

    # Scenario A/C (1): Active-steer provider (MASO/Codex/Claude) emits TURN_COMPLETED(status="cancelled", steered=True)
    # on an in-flight subagent_result wakeup turn -> marked completed / delivered, never failed or skipped.
    s1 = (
        await client.post("/api/subagents", json=_body(path, notify_parent="always", keep=True))
    ).json()
    _, t1 = await service.wait_turn(s1["subagent_id"], s1["turn_id"], 5)
    await _eventually(lambda: t1.parent_notify_status == "queued")
    await inbox.pump("parent")
    assert len(delivered_inbox) == 1
    wakeup_1 = delivered_inbox[-1]
    inbox._wakeup.clear()

    await messages.observe_completion(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-parent",
            tab_id="parent",
            agent_type=AgentType.MASO,
            turn_id=wakeup_1.turn_id,
            type=AgentStreamEventType.TURN_COMPLETED,
            payload={"status": "cancelled", "steered": True},
            created_at=datetime.now(timezone.utc),
        )
    )
    assert inbox.messages[wakeup_1.message_id].state == "completed"
    assert t1.parent_notify_status == "delivered"
    assert t1.parent_notify_error is None
    assert not inbox._wakeup.is_set()

    # Scenario A/C (2): Fallback-steer provider (Cursor, supports_active_steering=False) interrupts
    # an in-flight subagent_result wakeup turn -> carries the interrupted wakeup context into the
    # replacement turn and marks the notification delivered.
    s2 = (
        await client.post(
            "/api/subagents",
            json={**_body(path, notify_parent="always", keep=True), "name": "Cursor Child"},
        )
    ).json()
    _, t2 = await service.wait_turn(s2["subagent_id"], s2["turn_id"], 5)
    await _eventually(lambda: t2.parent_notify_status == "queued")
    await inbox.pump("parent")
    assert len(delivered_inbox) == 2
    wakeup_2 = delivered_inbox[-1]

    sent_fallback: list[dict[str, Any]] = []

    class FallbackCursorManager:
        def get_tailer(self, session_id: str):
            return SimpleNamespace(
                _active_turn_id=wakeup_2.turn_id,
                native_transport=SimpleNamespace(supports_active_steering=False),
            )

        async def send_message(self, session, text, images, client_turn_id, **kwargs):
            # Fallback steer cancels the active turn before starting the replacement turn
            await inbox.completed("parent", wakeup_2.turn_id, "cancelled", steered=False)
            sent_fallback.append({"text": text, "visible_text": kwargs.get("visible_text")})

    cursor_session = SimpleNamespace(
        id="terminal-tab-parent",
        workspace_id="terminal-tabs",
        tab_id="parent",
        agent_type=AgentType.CURSOR,
    )
    bindings = SimpleNamespace(
        is_chat_native=lambda s: True,
        decode_attachments=lambda atts: ([], []),
        capabilities_for=None,
    )
    monkeypatch.setattr(dispatch_module, "require_tab_input_available", lambda tab_id: None)

    await dispatch_module.send_to_native(
        cursor_session,  # type: ignore[arg-type]
        dispatch_module.AgentStreamSendRequest(
            text="Focus on the regression test instead",
            client_turn_id="cursor-steer-turn",
            delivery="steer",
        ),
        FallbackCursorManager(),  # type: ignore[arg-type]
        bindings,  # type: ignore[arg-type]
    )
    assert len(sent_fallback) == 1
    assert sent_fallback[0]["visible_text"] == "Focus on the regression test instead"
    assert s2["subagent_id"] in sent_fallback[0]["text"]
    assert inbox.messages[wakeup_2.message_id].state == "completed"
    assert t2.parent_notify_status == "delivered"
    assert t2.parent_notify_error is None

    # Scenario A/C (3): TailerManager.turn_in_flight remains True while _steer_in_progress
    # bridges the fallback-steer teardown-to-send gap.
    from claude_hub.services.agent_stream.tailer import TailerManager

    mgr = TailerManager(lambda sid: None)
    fake_tailer = SimpleNamespace(
        _native_transport=SimpleNamespace(turn_in_flight=False),
        _steer_in_progress=True,
    )
    monkeypatch.setattr(mgr, "_get_or_create", lambda sess: asyncio.sleep(0, result=fake_tailer))
    assert await mgr.turn_in_flight(cursor_session) is True  # type: ignore[arg-type]
    fake_tailer._steer_in_progress = False
    assert await mgr.turn_in_flight(cursor_session) is False  # type: ignore[arg-type]
    await inbox.stop()


async def test_steer_partial_absorption_preserves_late_coalesced_subagent_and_resets_steer_guard(
    env, monkeypatch
) -> None:
    from types import SimpleNamespace

    from claude_hub.api.routes.agent_stream import dispatch as dispatch_module
    from claude_hub.api.routes.agent_stream import messages
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer, TailerManager
    from claude_hub.services.chat_message_inbox import (
        ChatMessageInbox,
        InboxEvidence,
        InboxTarget,
    )

    chats, service, client, path = env
    chats.behavior = FakeChats.answer
    delivered_inbox = []

    async def submit(item, before_delivery):
        before_delivery()
        delivered_inbox.append(item)

    async def evidence(item):
        return InboxEvidence("absent")

    inbox = ChatMessageInbox(
        path / "inbox-steer-partial.json",
        lambda tab: InboxTarget("inc"),
        submit,
        evidence,
    )
    monkeypatch.setattr(messages, "_inbox", inbox)

    async def notify(tab_id, **kwargs):
        return (await messages.get_inbox().enqueue_subagent_result(tab_id, **kwargs)).message_id

    service.runtime.notify_parent_tab = notify

    # 1. Subagent s1 completes and is queued in msg_id before send_to_native(delivery="steer").
    #    While manager.send_message() is awaiting, s_late completes and coalesces into msg_id.
    s1 = (
        await client.post(
            "/api/subagents",
            json={
                **_body(path, prompt="early-1", notify_parent="always", keep=True),
                "name": "Early",
            },
        )
    ).json()
    _, t1 = await service.wait_turn(s1["subagent_id"], s1["turn_id"], 5)
    await _eventually(lambda: t1.parent_notify_status == "queued")
    msg_id = t1.parent_notify_message_id
    assert msg_id is not None

    s_late_data: dict[str, Any] = {}

    class WindowManager:
        def get_tailer(self, session_id: str):
            return SimpleNamespace(
                _active_turn_id="parent-turn-1",
                native_transport=SimpleNamespace(
                    supports_active_steering=True,
                    steer_active_turn=lambda text, images=None: True,
                ),
            )

        async def send_message(self, session, text, images, client_turn_id, **kwargs):
            # During the async send_message window, a second subagent completes and coalesces
            # into the same unsent envelope msg_id!
            s_late = (
                await client.post(
                    "/api/subagents",
                    json={
                        **_body(path, prompt="late-2", notify_parent="always", keep=True),
                        "name": "Late",
                    },
                )
            ).json()
            _, t_late = await service.wait_turn(s_late["subagent_id"], s_late["turn_id"], 5)
            await _eventually(lambda: t_late.parent_notify_status == "queued")
            s_late_data["subagent_id"] = s_late["subagent_id"]
            s_late_data["turn"] = t_late

    parent_session = SimpleNamespace(
        id="terminal-tab-parent",
        workspace_id="terminal-tabs",
        tab_id="parent",
        agent_type=AgentType.MASO,
    )
    bindings = SimpleNamespace(
        is_chat_native=lambda s: True,
        decode_attachments=lambda atts: ([], []),
        capabilities_for=None,
    )
    monkeypatch.setattr(dispatch_module, "require_tab_input_available", lambda tab_id: None)

    await dispatch_module.send_to_native(
        parent_session,  # type: ignore[arg-type]
        dispatch_module.AgentStreamSendRequest(
            text="Steer while late subagent finishes",
            client_turn_id="steer-window-turn",
            delivery="steer",
        ),
        WindowManager(),  # type: ignore[arg-type]
        bindings,  # type: ignore[arg-type]
    )

    t_late = s_late_data["turn"]
    # s1 was absorbed by the steer and marked delivered (parent_notify_message_id cleared),
    # while s_late remains queued in msg_id and is delivered on the next pump!
    assert t1.parent_notify_status == "delivered"
    assert t1.parent_notify_message_id is None
    assert t_late.parent_notify_status == "queued"
    assert t_late.parent_notify_message_id == msg_id
    assert inbox.messages[msg_id].state == "queued"
    assert s1["subagent_id"] not in inbox.messages[msg_id].message
    assert s_late_data["subagent_id"] in inbox.messages[msg_id].message

    await inbox.pump("parent")
    assert len(delivered_inbox) == 1
    assert s_late_data["subagent_id"] in delivered_inbox[0].message
    await inbox.completed("parent", delivered_inbox[0].turn_id, "completed")
    assert t_late.parent_notify_status == "delivered"

    # 2. _steer_in_progress is always reset to False if _cancel_active_turn_locked raises
    #    or if send_message is cancelled before spawning _run_submit_to_provider.
    now = datetime.now(timezone.utc)
    real_session: Any = SimpleNamespace(
        id="terminal-tab-parent",
        workspace_id="terminal-tabs",
        tab_id="parent",
        agent_type=AgentType.CURSOR,
        chat_mode=SimpleNamespace(value="agent"),
        cwd=str(path),
        created_at=now,
        updated_at=now,
    )
    transport = SimpleNamespace(
        _started=True,
        turn_in_flight=True,
        supports_active_steering=False,
        active_thread_id=None,
    )
    tailer = SessionTailer(
        workspace_id="terminal-tabs",
        session_id="terminal-tab-parent",
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: real_session,
        store=AgentStreamStore("terminal-tabs", "terminal-tab-parent"),
        native_transport=transport,  # type: ignore[arg-type]
    )
    mgr = TailerManager(lambda sid: real_session)
    monkeypatch.setattr(mgr, "_get_or_create", lambda sess: asyncio.sleep(0, result=tailer))

    async def fail_cancel(*args: Any, **kwargs: Any) -> None:
        assert tailer._steer_in_progress is True
        raise RuntimeError("teardown failed")

    monkeypatch.setattr(tailer, "_cancel_active_turn_locked", fail_cancel)
    with pytest.raises(RuntimeError, match="teardown failed"):
        await tailer.send_message("steer fail", [], "t-fail", delivery="steer")
    assert tailer._steer_in_progress is False
    transport.turn_in_flight = False
    assert await mgr.turn_in_flight(real_session) is False

    # Also test asyncio.CancelledError inside before_send after fallback teardown:
    transport.turn_in_flight = True

    async def ok_cancel(*args: Any, **kwargs: Any) -> None:
        assert tailer._steer_in_progress is True
        transport.turn_in_flight = False

    async def cancel_before_send() -> None:
        assert tailer._steer_in_progress is True
        raise asyncio.CancelledError("client disconnected before submit")

    monkeypatch.setattr(tailer, "_cancel_active_turn_locked", ok_cancel)
    with pytest.raises(asyncio.CancelledError):
        await tailer.send_message(
            "steer cancelled",
            [],
            "t-cancel",
            delivery="steer",
            before_send=cancel_before_send,
        )
    assert tailer._steer_in_progress is False
    assert await mgr.turn_in_flight(real_session) is False
    await inbox.stop()


# ── time budget: wind-down steer, salvage, and the retention lease ──────


async def test_dispatch_winddown_nudges_the_running_turn_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from claude_hub.api import agent_stream as stream_api
    from claude_hub.models.agent_stream import AgentStreamEventType
    from claude_hub.services import dot as dot_module
    from claude_hub.services.subagent_timeout import TurnDeadlineController

    monkeypatch.setattr(
        dot_module, "get_dot_service", lambda: SimpleNamespace(is_dot_tab=lambda _t: False)
    )

    class Manager:
        def __init__(self) -> None:
            self.queue: asyncio.Queue[Any] = asyncio.Queue()
            self.nudges: List[Dict[str, Any]] = []
            self.cancelled: List[Optional[str]] = []
            self.queue.put_nowait(
                SimpleNamespace(
                    turn_id="t-1",
                    type=AgentStreamEventType.TURN_COMPLETED,
                    payload={
                        "status": "completed",
                        "assistant_text": "Wrapped up: 9 files merged, tests green.",
                    },
                )
            )

        async def subscribe_completion(self, _session: Any) -> asyncio.Queue[Any]:
            return self.queue

        def unsubscribe_completion(self, _session_id: str, _queue: Any) -> None:
            pass

        async def nudge_active_turn(self, _session: Any, text: str, turn_id: str) -> bool:
            self.nudges.append({"text": text, "turn_id": turn_id})
            return True

        async def cancel_turn(self, _session: Any, expected_turn_id: Any = None) -> bool:
            self.cancelled.append(expected_turn_id)
            return True

    manager = Manager()

    async def dispatch(_tab_id: str, request: Any, **_kwargs: Any) -> str:
        return str(request.client_turn_id)

    session = SimpleNamespace(id="terminal-tab-tab-1", tab_id="tab-1")
    monkeypatch.setattr(stream_api, "_terminal_tab_session_or_404", lambda _tab_id: session)
    monkeypatch.setattr(stream_api, "_get_tab_tailer_manager", lambda: manager)
    monkeypatch.setattr(stream_api, "_dispatch_tab_stream_input", dispatch)
    controller = TurnDeadlineController(
        180.0,
        started_at=asyncio.get_running_loop().time() - 175.0,
        wind_down_lead_seconds=120.0,
        max_total_extension_seconds=0.0,
    )
    answer = await stream_api.dispatch_tab_chat_and_wait(
        "tab-1",
        "hi",
        "t-1",
        timeout_seconds=180.0,
        prefer_final_text=True,
        deadline_controller=controller,
    )
    assert answer == "Wrapped up: 9 files merged, tests green."
    assert manager.cancelled == []
    assert len(manager.nudges) == 1
    nudge = manager.nudges[0]
    assert nudge["turn_id"] == "t-1"
    assert "Do not start new file edits" in nudge["text"]
    assert controller.wind_down_issued is True


async def test_dispatch_winddown_is_skipped_when_the_notice_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from claude_hub.api import agent_stream as stream_api
    from claude_hub.services import dot as dot_module
    from claude_hub.services.subagent_timeout import TurnDeadlineController

    monkeypatch.setattr(
        dot_module, "get_dot_service", lambda: SimpleNamespace(is_dot_tab=lambda _t: False)
    )

    class Manager:
        def __init__(self) -> None:
            self.queue: asyncio.Queue[Any] = asyncio.Queue()
            self.cancelled: List[Optional[str]] = []
            self.nudges = 0

        async def subscribe_completion(self, _session: Any) -> asyncio.Queue[Any]:
            return self.queue

        def unsubscribe_completion(self, _session_id: str, _queue: Any) -> None:
            pass

        async def nudge_active_turn(self, _session: Any, text: str, turn_id: str) -> bool:
            self.nudges += 1
            return False

        async def cancel_turn(self, _session: Any, expected_turn_id: Any = None) -> bool:
            self.cancelled.append(expected_turn_id)
            return True

    manager = Manager()

    async def dispatch(_tab_id: str, request: Any, **_kwargs: Any) -> str:
        return str(request.client_turn_id)

    session = SimpleNamespace(id="terminal-tab-tab-1", tab_id="tab-1")
    monkeypatch.setattr(stream_api, "_terminal_tab_session_or_404", lambda _tab_id: session)
    monkeypatch.setattr(stream_api, "_get_tab_tailer_manager", lambda: manager)
    monkeypatch.setattr(stream_api, "_dispatch_tab_stream_input", dispatch)
    controller = TurnDeadlineController(0.05, started_at=asyncio.get_running_loop().time())
    with pytest.raises(TimeoutError):
        await stream_api.dispatch_tab_chat_and_wait(
            "tab-1", "hi", "t-1", timeout_seconds=0.05, deadline_controller=controller
        )
    assert manager.nudges == 0  # budget too short for a wind-down
    assert manager.cancelled == ["t-1"]


async def test_plain_dispatch_without_a_controller_keeps_the_wall_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from claude_hub.api import agent_stream as stream_api
    from claude_hub.services import dot as dot_module

    monkeypatch.setattr(
        dot_module, "get_dot_service", lambda: SimpleNamespace(is_dot_tab=lambda _t: False)
    )

    class Manager:
        def __init__(self) -> None:
            self.queue: asyncio.Queue[Any] = asyncio.Queue()
            self.cancelled: List[Optional[str]] = []

        async def subscribe_completion(self, _session: Any) -> asyncio.Queue[Any]:
            return self.queue

        def unsubscribe_completion(self, _session_id: str, _queue: Any) -> None:
            pass

        async def cancel_turn(self, _session: Any, expected_turn_id: Any = None) -> bool:
            self.cancelled.append(expected_turn_id)
            return True

    manager = Manager()

    async def dispatch(_tab_id: str, request: Any, **_kwargs: Any) -> str:
        return str(request.client_turn_id)

    session = SimpleNamespace(id="terminal-tab-tab-1", tab_id="tab-1")
    monkeypatch.setattr(stream_api, "_terminal_tab_session_or_404", lambda _tab_id: session)
    monkeypatch.setattr(stream_api, "_get_tab_tailer_manager", lambda: manager)
    monkeypatch.setattr(stream_api, "_dispatch_tab_stream_input", dispatch)
    with pytest.raises(TimeoutError):
        await stream_api.dispatch_tab_chat_and_wait("tab-1", "hi", "t-1", timeout_seconds=0.05)
    assert manager.cancelled == ["t-1"]


async def test_timeout_returns_a_salvage_digest_and_stays_resumable(tmp_path: Path) -> None:
    from claude_hub.models.subagent import (
        SubagentCreate,
        SubagentSalvageDigest,
        SubagentSalvageGitState,
        SubagentSalvageToolStep,
        SubagentTurnCreate,
        SubagentTurnStatus,
    )

    chats = FakeChats()
    chats.add_tab("parent", cwd=str(tmp_path))

    async def never(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await asyncio.Event().wait()
        return ""

    chats.behavior = never
    collected: List[Any] = []

    async def collect(record: Any, turn: Any, turn_ids: Any) -> SubagentSalvageDigest:
        collected.append((turn.turn_id, tuple(turn_ids)))
        return SubagentSalvageDigest(
            tool_calls_total=2,
            tool_calls_failed=0,
            recent_tools=[
                SubagentSalvageToolStep(
                    name="exec_command", target="pytest -q", status="completed", preview="12 passed"
                )
            ],
            inflight_tools=[
                SubagentSalvageToolStep(
                    name="exec_command", target="pytest -q tests/b.py", status="running"
                )
            ],
            git_state=SubagentSalvageGitState(
                branch="feat/x", dirty_count=2, dirty_files=["M a.py"]
            ),
        )

    runtime = chats.runtime()
    runtime.collect_salvage = collect
    service = SubagentService(
        tmp_path / "subagents.json",
        runtime,
        archive_grace_seconds=0,
        timeout_retention_seconds=0.5,
    )
    await service.start()
    try:
        record, turn = await service.create(
            SubagentCreate(
                agent_type=AgentType.CODEX,
                prompt="p",
                parent_tab_id="parent",
                timeout_seconds=0.1,
            )
        )
        await service.wait_turn(record.id, turn.turn_id, 5)
        assert turn.status == SubagentTurnStatus.TIMEOUT
        # The answer stays empty on a timeout; the digest carries the evidence.
        assert turn.final_text is None
        assert turn.salvage is not None
        assert turn.salvage.tool_calls_total == 2
        assert turn.salvage.effective_timeout_seconds == pytest.approx(0.1)
        assert collected and collected[0][1] == (turn.turn_id,)
        assert "Progress recovered at timeout:" in (turn.error or "")
        assert "12 passed" in (turn.error or "")
        assert f"claude-hub agent send {record.id}" in (turn.error or "")
        assert record.retain_until is not None
        assert record.closed is False
        assert chats.tabs[record.tab_id or ""].archived is False

        # Hot resume inside the lease: same Chat, no archive in between.
        chats.behavior = FakeChats.answer
        resumed, resumed_turn = await service.send(
            record.id, SubagentTurnCreate(prompt="finish the run")
        )
        assert resumed.retain_until is None
        await service.wait_turn(resumed.id, resumed_turn.turn_id, 5)
        assert resumed_turn.status == SubagentTurnStatus.COMPLETED
    finally:
        await service.stop()


async def test_unresumed_timeout_lease_archives_the_tab(tmp_path: Path) -> None:
    from claude_hub.models.subagent import SubagentCreate, SubagentTurnStatus

    chats = FakeChats()
    chats.add_tab("parent", cwd=str(tmp_path))

    async def never(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await asyncio.Event().wait()
        return ""

    chats.behavior = never
    service = SubagentService(
        tmp_path / "subagents.json",
        chats.runtime(),
        archive_grace_seconds=0,
        timeout_retention_seconds=0.2,
    )
    await service.start()
    try:
        record, turn = await service.create(
            SubagentCreate(
                agent_type=AgentType.CODEX,
                prompt="p",
                parent_tab_id="parent",
                timeout_seconds=0.1,
            )
        )
        await service.wait_turn(record.id, turn.turn_id, 5)
        assert turn.status == SubagentTurnStatus.TIMEOUT
        assert chats.tabs[record.tab_id or ""].archived is False
        await _eventually(lambda: chats.tabs[record.tab_id or ""].archived)
        assert record.closed is True
        assert record.retain_until is None
    finally:
        await service.stop()


async def test_timeout_lease_reconciles_across_a_restart(tmp_path: Path) -> None:
    from claude_hub.models.subagent import SubagentCreate, SubagentTurnStatus

    chats = FakeChats()
    chats.add_tab("parent", cwd=str(tmp_path))

    async def never(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await asyncio.Event().wait()
        return ""

    chats.behavior = never
    service = SubagentService(
        tmp_path / "subagents.json",
        chats.runtime(),
        archive_grace_seconds=0,
        timeout_retention_seconds=0.4,
    )
    await service.start()
    record, turn = await service.create(
        SubagentCreate(
            agent_type=AgentType.CODEX,
            prompt="p",
            parent_tab_id="parent",
            timeout_seconds=0.1,
        )
    )
    await service.wait_turn(record.id, turn.turn_id, 5)
    assert turn.status == SubagentTurnStatus.TIMEOUT
    await service.stop()  # the reaper is cancelled with the service

    restarted = SubagentService(
        tmp_path / "subagents.json",
        chats.runtime(),
        archive_grace_seconds=0,
        timeout_retention_seconds=0.4,
    )
    await restarted.start()
    try:
        assert restarted.get(record.id).closed is False
        await _eventually(lambda: chats.tabs[record.tab_id or ""].archived, timeout=5.0)
        assert restarted.get(record.id).closed is True
    finally:
        await restarted.stop()


def test_parent_notify_status_reflects_an_accepted_wakeup(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from claude_hub.api.routes.agent_stream import messages as messages_module
    from claude_hub.models.subagent import SubagentSummary, SubagentTurnStatus
    from claude_hub.services import subagent_parent_notify as notify

    started = datetime.now(timezone.utc)
    record = subagents_service.Subagent(
        id="sa-notify",
        parent_tab_id="parent-tab",
        agent_type=AgentType.CODEX,
        cwd="/repo",
        name="codex subagent: x",
        created_at=started,
    )
    turn = subagents_service.SubagentTurn(
        turn_id="turn-1",
        status=SubagentTurnStatus.TIMEOUT,
        started_at=started,
        completed_at=started,
        timeout_seconds=60,
        parent_notify_status="queued",
        parent_notify_message_id="msg-1",
        notify_parent="auto",
    )
    record.turns.append(turn)

    class Inbox:
        _closing = False
        messages = {
            "msg-1": SimpleNamespace(
                state="accepted", error=None, tab_id="parent-tab", kind="subagent_result"
            )
        }

    monkeypatch.setattr(messages_module, "_inbox", Inbox(), raising=False)
    assert notify.effective_parent_notify_status(turn) == ("delivered", None)
    projected = notify.project_summary(SubagentSummary.of(record))
    assert projected.parent_notify_status == "delivered"
    # The sibling status must not keep advertising it as pending delivery.
    assert "msg" not in notify.format_sibling_subagent_status("parent-tab")
    # Liveness still waits for the parent turn to finish.
    monkeypatch.setattr(
        subagents_service,
        "_service",
        SimpleNamespace(
            _shutting_down=False,
            _subagents={record.id: record},
            has_running_for_parent=lambda _tab: False,
        ),
    )
    assert notify.parent_has_outstanding_subagent_work("parent-tab") is True

    class Finished(Inbox):
        messages = {"msg-1": SimpleNamespace(state="failed", error="parent turn failed")}

    monkeypatch.setattr(messages_module, "_inbox", Finished(), raising=False)
    assert notify.effective_parent_notify_status(turn) == (
        "failed",
        "parent turn failed",
    )

    class Waiting(Inbox):
        messages = {"msg-1": SimpleNamespace(state="waiting", error=None)}

    monkeypatch.setattr(messages_module, "_inbox", Waiting(), raising=False)
    assert notify.effective_parent_notify_status(turn) == ("queued", None)


def test_turn_budget_mirrors_renewals_onto_the_record(tmp_path: Path) -> None:
    import time

    from claude_hub.models.subagent import SubagentTurnStatus
    from claude_hub.services.subagent_timeout import TurnProgressSnapshot

    chats = FakeChats()
    service = SubagentService(tmp_path / "subagents.json", chats.runtime())
    turn = subagents_service.SubagentTurn(
        turn_id="turn-1",
        status=SubagentTurnStatus.RUNNING,
        started_at=datetime.now(timezone.utc),
        timeout_seconds=2700,
        initial_timeout_seconds=2700,
    )
    from claude_hub.services.subagent_timeout import build_deadline_controller

    controller = build_deadline_controller(turn, on_change=service._budget_recorder(turn))
    now = time.monotonic()
    controller.started_at = now - 2600.0
    controller.deadline = now + 200.0
    decision = controller.evaluate(
        now,
        TurnProgressSnapshot(last_activity_at=now, active_tool_calls=1, latest_tool_started_at=now),
    )
    assert decision.renewal_count == 1
    assert turn.renewal_count == 1
    assert turn.timeout_seconds == pytest.approx(controller.effective_timeout_seconds)
    assert turn.timeout_seconds > 2700


async def test_failed_save_keeps_the_timeout_lease_and_the_retry_resumes(tmp_path: Path) -> None:
    """A persistence failure must not consume the hot-resume lease.

    ``send`` drops the lease before its atomic save so the reaper cannot close
    the Chat under a live turn. When that save fails the documented recovery is
    "retry with the same call_id", so the lease and its reaper have to come back;
    otherwise the retry hits 409 and the tab is never archived.
    """
    from claude_hub.models.subagent import (
        SubagentCreate,
        SubagentTurnCreate,
        SubagentTurnStatus,
    )
    from claude_hub.services.subagents import SubagentError

    chats = FakeChats()

    async def never(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await asyncio.Event().wait()
        return ""

    chats.behavior = never
    service = SubagentService(
        tmp_path / "subagents.json",
        chats.runtime(),
        archive_grace_seconds=0,
        timeout_retention_seconds=30,
    )
    await service.start()
    try:
        record, turn = await service.create(
            SubagentCreate(
                agent_type=AgentType.CODEX,
                prompt="p",
                cwd=str(tmp_path),
                timeout_seconds=0.1,
            )
        )
        await service.wait_turn(record.id, turn.turn_id, 5)
        assert turn.status == SubagentTurnStatus.TIMEOUT
        lease = record.retain_until
        assert lease is not None
        assert record.id in service._retain_tasks

        real_save = service._save
        fail_next = {"armed": False}

        async def flaky_save(pending: Any = None) -> None:
            if fail_next["armed"]:
                fail_next["armed"] = False
                raise OSError("disk full")
            await real_save(pending)

        service._save = flaky_save  # type: ignore[method-assign]
        fail_next["armed"] = True
        with pytest.raises(SubagentError) as raised:
            await service.send(
                record.id, SubagentTurnCreate(prompt="finish the run", call_id="c-resume")
            )
        assert raised.value.status == 503
        assert "Retry with the same call_id" in raised.value.detail
        # The rejected attempt rolled the lease back exactly as it was.
        assert record.retain_until == lease
        assert record.id in service._retain_tasks
        assert all(item.status != SubagentTurnStatus.RUNNING for item in record.turns)

        chats.behavior = FakeChats.answer
        resumed, resumed_turn = await service.send(
            record.id, SubagentTurnCreate(prompt="finish the run", call_id="c-resume")
        )
        assert resumed.retain_until is None
        await service.wait_turn(resumed.id, resumed_turn.turn_id, 5)
        assert resumed_turn.status == SubagentTurnStatus.COMPLETED
    finally:
        await service.stop()
