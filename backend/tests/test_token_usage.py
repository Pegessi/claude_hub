import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from claude_hub.models import AgentStreamEvent, AgentStreamEventType, AgentType
from claude_hub.models.agent_stream import (
    accumulate_provider_usage,
    combine_turn_usage_breakdown,
    diff_provider_usage,
    normalize_provider_usage,
)
from claude_hub.services.agent_stream.base import NormalizeContext
from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter
from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter
from claude_hub.services.agent_stream.maso_events import MasoEventAdapter
from claude_hub.services.agent_stream.store import AgentStreamStore
from claude_hub.services.local_storage import write_document
from claude_hub.services.token_usage import read_token_usage


def _ctx(
    session_id: str = "sess-1",
    tab_id: str = "tab-1",
    agent_type: AgentType = AgentType.CODEX,
    run_epoch: int = 1,
    turn_id: str = "turn-1",
    main_thread_id: str | None = "main-thread",
) -> NormalizeContext:
    return NormalizeContext(
        session_id=session_id,
        tab_id=tab_id,
        agent_type=agent_type,
        run_epoch=run_epoch,
        turn_id=turn_id,
        main_thread_id=main_thread_id,
    )


def test_normalize_provider_usage_claude_includes_cache_read_and_write_in_total_input() -> None:
    usage = normalize_provider_usage(
        {
            "usage": {
                "input_tokens": 120,
                "cache_read_input_tokens": 5000,
                "cache_creation_input_tokens": 800,
                "output_tokens": 250,
            },
            "model": "claude-sonnet-4-6",
        },
        "claude",
    )
    assert usage == {
        "input": 5920,
        "cached": 5000,
        "cache_write": 800,
        "output": 250,
        "reasoning": 0,
        "total": 1170,  # (5920 - 5000) + 250 = 920 uncached + 250 output
        "source": "claude",
        "model": "claude-sonnet-4-6",
    }


def test_maso_adapter_aggregates_root_and_child_calls_without_double_counting_replays() -> None:
    adapter = MasoEventAdapter()
    ctx = _ctx(agent_type=AgentType.MASO, main_thread_id=None)

    root_id = "agent-root"
    child_id = "agent-child-1"

    # Root step 1
    adapter.normalize_line(
        {
            "type": "post_llm_response",
            "root_agent_id": root_id,
            "data": {
                "agent_id": root_id,
                "id": "call-root-1",
                "content": "Delegating to subagent.",
                "usage": {
                    "prompt_tokens": 1000,
                    "cached_tokens": 600,
                    "cache_write_tokens": 100,
                    "completion_tokens": 80,
                    "reasoning_tokens": 20,
                    "total_tokens": 1080,
                    "model": "kimi-k2.5",
                },
            },
        },
        ctx,
    )
    # Duplicate replay of root step 1 (same id) must be ignored
    adapter.normalize_line(
        {
            "type": "post_llm_response",
            "root_agent_id": root_id,
            "data": {
                "agent_id": root_id,
                "id": "call-root-1",
                "content": "Delegating to subagent.",
                "usage": {
                    "prompt_tokens": 1000,
                    "cached_tokens": 600,
                    "cache_write_tokens": 100,
                    "completion_tokens": 80,
                    "reasoning_tokens": 20,
                    "total_tokens": 1080,
                    "model": "kimi-k2.5",
                },
            },
        },
        ctx,
    )
    # Child subagent step
    adapter.normalize_line(
        {
            "type": "post_llm_response",
            "root_agent_id": root_id,
            "data": {
                "agent_id": child_id,
                "id": "call-child-1",
                "content": "Child analysis done.",
                "usage": {
                    "prompt_tokens": 500,
                    "cached_tokens": 200,
                    "completion_tokens": 50,
                    "reasoning_tokens": 10,
                    "total_tokens": 550,
                    "model": "deepseek-v3.2",
                },
            },
        },
        ctx,
    )
    # Settle tree
    settled = adapter.normalize_line(
        {
            "type": "hub_tree_settled",
            "root_agent_id": root_id,
            "data": {"agent_id": root_id, "stop_reason": "end_turn"},
        },
        ctx,
    )
    assert len(settled) == 1
    assert settled[0].type == AgentStreamEventType.TURN_COMPLETED
    usage = settled[0].payload["usage"]
    # Main usage stays on top-level input/output/total
    assert usage["input"] == 1000
    assert usage["cached"] == 600
    assert usage["cache_write"] == 100
    assert usage["output"] == 80
    assert usage["reasoning"] == 20
    assert usage["total"] == 480
    # Child usage is attributed under children
    assert usage["children"]["input"] == 500
    assert usage["children"]["cached"] == 200
    assert usage["children"]["output"] == 50
    assert usage["children"]["total"] == 350
    assert child_id in usage["children"]["by_thread"]
    assert set(usage["by_model"].keys()) == {"kimi-k2.5", "deepseek-v3.2"}


def test_codex_adapter_accumulates_multistep_cumulative_deltas_and_rollout_token_count() -> None:
    adapter = CodexJsonlAdapter()
    ctx1 = _ctx(turn_id="turn-1", run_epoch=1)

    # Turn 1 has two model steps reported via cumulative `total` + single-step `last`
    adapter.normalize_line(
        {
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": "main-thread",
                "tokenUsage": {
                    "last": {"inputTokens": 1000, "cachedInputTokens": 400, "outputTokens": 50},
                    "total": {"inputTokens": 1000, "cachedInputTokens": 400, "outputTokens": 50},
                },
            },
        },
        ctx1,
    )
    adapter.normalize_line(
        {
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": "main-thread",
                "tokenUsage": {
                    "last": {"inputTokens": 1200, "cachedInputTokens": 900, "outputTokens": 70},
                    "total": {"inputTokens": 2200, "cachedInputTokens": 1300, "outputTokens": 120},
                },
            },
        },
        ctx1,
    )
    done1 = adapter.normalize_line(
        {
            "method": "turn/completed",
            "params": {"threadId": "main-thread", "turn": {"id": "t1", "status": "completed"}},
        },
        ctx1,
    )
    usage1 = done1[0].payload["usage"]
    assert usage1["input"] == 2200
    assert usage1["cached"] == 1300
    assert usage1["output"] == 120
    assert usage1["total"] == (2200 - 1300) + 120

    # Turn 2 continues the same thread cumulative counter: only the delta for Turn 2 is charged
    ctx2 = _ctx(turn_id="turn-2", run_epoch=2)
    adapter.normalize_line(
        {
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": "main-thread",
                "tokenUsage": {
                    "last": {"inputTokens": 500, "cachedInputTokens": 200, "outputTokens": 30},
                    "total": {"inputTokens": 2700, "cachedInputTokens": 1500, "outputTokens": 150},
                },
            },
        },
        ctx2,
    )
    done2 = adapter.normalize_line(
        {
            "method": "turn/completed",
            "params": {"threadId": "main-thread", "turn": {"id": "t2", "status": "completed"}},
        },
        ctx2,
    )
    usage2 = done2[0].payload["usage"]
    assert usage2["input"] == 500
    assert usage2["cached"] == 200
    assert usage2["output"] == 30
    assert usage2["total"] == 330


def test_claude_adapter_records_subagent_and_model_usage() -> None:
    adapter = ClaudeJsonlAdapter()
    ctx = _ctx(agent_type=AgentType.CLAUDE, turn_id="turn-c1")

    # Main assistant message
    adapter.normalize_line(
        {
            "type": "assistant",
            "message": {
                "id": "msg-main-1",
                "model": "claude-sonnet-4-6",
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 900,
                    "cache_creation_input_tokens": 50,
                    "output_tokens": 40,
                },
                "content": [{"type": "text", "text": "Checking subagent."}],
            },
        },
        ctx,
    )
    # Subagent assistant message (parent_tool_use_id set)
    adapter.normalize_line(
        {
            "type": "assistant",
            "parent_tool_use_id": "toolu_sub_1",
            "message": {
                "id": "msg-sub-1",
                "model": "claude-haiku-4-5",
                "usage": {
                    "input_tokens": 50,
                    "cache_read_input_tokens": 200,
                    "output_tokens": 30,
                },
                "content": [{"type": "text", "text": "Subagent result."}],
            },
        },
        ctx,
    )
    # Result record
    res = adapter.normalize_line(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "Checking subagent.",
            "usage": {
                "input_tokens": 100,
                "cache_read_input_tokens": 900,
                "cache_creation_input_tokens": 50,
                "output_tokens": 40,
            },
        },
        ctx,
    )
    assert len(res) == 1
    usage = res[0].payload["usage"]
    assert usage["input"] == 1050
    assert usage["cached"] == 900
    assert usage["cache_write"] == 50
    assert usage["output"] == 40
    assert usage["children"]["input"] == 250
    assert usage["children"]["cached"] == 200
    assert usage["children"]["output"] == 30
    assert "toolu_sub_1" in usage["children"]["by_thread"]
    assert set(usage["by_model"].keys()) == {"claude-sonnet-4-6", "claude-haiku-4-5"}


@pytest.mark.asyncio
async def test_token_usage_service_aggregates_chats_tasks_models_children_and_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime_home = tmp_path / "runtime"
    state_root = runtime_home / "workspaces"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    import importlib

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)
    monkeypatch.setattr("claude_hub.services.token_usage.local_maso_candidates", lambda: [])

    now_iso = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc).isoformat()

    # 1. Create tabs.json: one main Codex chat, one Hub subagent chat spawned from it, and one unmetered Cursor chat
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-main-codex",
                    "name": "Main Feature Chat",
                    "agent_type": "codex",
                    "session_kind": "chat",
                    "env": {"CODEX_MODEL": "gpt-5.4"},
                    "port": 0,
                    "created_at": now_iso,
                    "is_active": True,
                },
                {
                    "id": "tab-sub-claude",
                    "name": "Subagent Helper",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "parent_tab_id": "tab-main-codex",
                    "subagent_id": "sub-1",
                    "env": {"CLAUDE_MODEL": "claude-sonnet-4-6"},
                    "port": 0,
                    "created_at": now_iso,
                    "is_active": False,
                },
                {
                    "id": "tab-cursor-unmetered",
                    "name": "Cursor Unmetered Chat",
                    "agent_type": "cursor",
                    "session_kind": "chat",
                    "env": {},
                    "port": 0,
                    "created_at": now_iso,
                    "is_active": False,
                },
            ]
        },
    )

    write_document(
        runtime_home / "subagents.json",
        {
            "subagents": [
                {
                    "id": "sub-1",
                    "tab_id": "tab-sub-claude",
                    "parent_tab_id": "tab-main-codex",
                    "provider": "claude",
                    "model": "claude-sonnet-4-6",
                    "status": "completed",
                    "created_at": now_iso,
                }
            ]
        },
    )

    # 2. Create Workspace with a worker session, reviewer session, and a Task
    ws_id = "ws-test-1"
    write_document(
        state_root / "workspaces.json",
        {"workspaces": [{"id": ws_id, "name": "claude_hub"}]},
    )
    write_document(
        state_root / ws_id / "state.json",
        {
            "workspace": {"id": ws_id, "name": "claude_hub"},
            "sessions": [
                {
                    "id": "worker-sess-1",
                    "workspace_id": ws_id,
                    "tab_id": "tab-worker-1",
                    "title": "Worker Agent 1",
                    "role": "worker",
                    "agent_type": "maso",
                    "status": "ready",
                    "env": {"MASO_MODEL": "kimi-k2.5"},
                    "created_at": now_iso,
                },
                {
                    "id": "reviewer-sess-1",
                    "workspace_id": ws_id,
                    "tab_id": "tab-reviewer-1",
                    "title": "Reviewer Agent 1",
                    "role": "reviewer",
                    "agent_type": "codex",
                    "status": "ready",
                    "env": {"CODEX_MODEL": "gpt-5.4"},
                    "created_at": now_iso,
                },
            ],
            "tasks": [
                {
                    "id": "task-alpha",
                    "workspace_id": ws_id,
                    "title": "Implement Token Usage Panel",
                    "status": "review",
                    "task_mode": "reviewed",
                    "session_id": "worker-sess-1",
                    "review_session_id": "reviewer-sess-1",
                    "created_at": now_iso,
                    "started_at": now_iso,
                }
            ],
        },
    )

    # 3. Append stream events to SQLite via AgentStreamStore
    main_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-main-codex")
    await main_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-main-codex",
            tab_id="tab-main-codex",
            agent_type=AgentType.CODEX,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-main-1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 2000,
                    "cached": 1500,
                    "output": 300,
                    "reasoning": 50,
                    "total": 800,
                    "source": "codex",
                    "model": "gpt-5.4",
                },
            },
            created_at=datetime.now(timezone.utc),
        )
    )

    sub_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-sub-claude")
    await sub_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-sub-claude",
            tab_id="tab-sub-claude",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-sub-1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 1000,
                    "cached": 600,
                    "cache_write": 100,
                    "output": 200,
                    "reasoning": 0,
                    "total": 600,
                    "source": "claude",
                    "model": "claude-sonnet-4-6",
                },
            },
            created_at=datetime.now(timezone.utc),
        )
    )

    cursor_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-cursor-unmetered")
    await cursor_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-cursor-unmetered",
            tab_id="tab-cursor-unmetered",
            agent_type=AgentType.CURSOR,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-cur-1",
            payload={"status": "completed"},
            created_at=datetime.now(timezone.utc),
        )
    )

    worker_store = AgentStreamStore(ws_id, "worker-sess-1")
    await worker_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="worker-sess-1",
            tab_id="tab-worker-1",
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="dispatch:task-alpha:1",
            payload={
                "status": "completed",
                "usage": combine_turn_usage_breakdown(
                    {
                        "input": 3000,
                        "cached": 2000,
                        "output": 400,
                        "reasoning": 100,
                        "total": 1400,
                        "source": "maso",
                        "model": "kimi-k2.5",
                    },
                    {
                        "native-child-99": {
                            "input": 800,
                            "cached": 300,
                            "output": 100,
                            "reasoning": 0,
                            "total": 600,
                            "source": "maso",
                            "model": "kimi-k2.5",
                        }
                    },
                    source="maso",
                    model="kimi-k2.5",
                ),
            },
            created_at=datetime.now(timezone.utc),
        )
    )

    reviewer_store = AgentStreamStore(ws_id, "reviewer-sess-1")
    await reviewer_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="reviewer-sess-1",
            tab_id="tab-reviewer-1",
            agent_type=AgentType.CODEX,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="review:task-alpha:1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 1500,
                    "cached": 1000,
                    "output": 250,
                    "reasoning": 40,
                    "total": 750,
                    "source": "codex",
                    "model": "gpt-5.4",
                },
            },
            created_at=datetime.now(timezone.utc),
        )
    )

    result = await read_token_usage()

    # Global totals must NOT double-count the Hub subagent chat or reviewer session
    # Main sessions:
    # - tab-main-codex main: 800
    # - worker-sess-1 main: 1400
    # => global main_totals.total = 800 + 1400 = 2200
    assert result.main_totals.total == 2200
    # Child totals:
    # - tab-sub-claude (Hub subagent): 600
    # - worker-sess-1 native child: 600
    # - reviewer-sess-1 (reviewer session): 750
    # => global child_totals.total = 1950
    assert result.child_totals.total == 1950
    assert result.totals.total == 4150
    assert result.total_turns == 5
    assert result.metered_turns == 4
    assert result.unmetered_turns == 1
    assert result.coverage == "partial"

    # Check parent Chat rollup: tab-main-codex includes its own main usage (800) + Hub subagent (600) = 1400
    main_chat = next(c for c in result.by_chat if c.chat_id == "tab-main-codex")
    assert main_chat.main_usage.total == 800
    assert main_chat.child_usage.total == 600
    assert main_chat.usage.total == 1400
    assert main_chat.child_count == 1
    assert {m.model for m in main_chat.by_model} == {"gpt-5.4", "claude-sonnet-4-6"}

    # Check unmetered Cursor chat is visibly marked unavailable rather than fabricated complete
    cursor_chat = next(c for c in result.by_chat if c.chat_id == "tab-cursor-unmetered")
    assert cursor_chat.coverage == "unavailable"
    assert cursor_chat.unmetered_turns == 1
    assert cursor_chat.usage.total == 0

    # Check Task rollup: worker (1400) + native child (600) + reviewer (750) = 2750
    task_summary = next(t for t in result.by_task if t.task_id == "task-alpha")
    assert task_summary.worker_usage.total == 1400
    assert task_summary.reviewer_usage.total == 750
    assert task_summary.child_usage.total == 1350  # native child (600) + reviewer (750)
    assert task_summary.usage.total == 2750
    assert task_summary.coverage == "complete"


@pytest.mark.asyncio
async def test_cycle2_regressions_historical_claude_maso_dict_subagents_workspace_name_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Synthetic regression suite covering all 5 Cycle-2 review findings:
    1. Historical Claude turn_completed payloads where cached > raw input must
       normalize to gross input = raw_input + cached + cache_write and never
       wipe out other providers' uncached_input when aggregating totals.
    2. Top-level MASO /api/token-usage `by_session` (not wrapped in `data`) and
       /api/sessions model lookup must populate MASO chats and workspace sessions,
       while tabs with `managed_session_id` must not create duplicate 0-turn shadow chats.
    3. Dict-keyed `subagents.json["subagents"]` (with `agent_type`) and naive local
       task timestamps vs UTC `turn_completed.created_at` must attribute child agents
       and shared reviewer sessions accurately without double-counting.
    4. Workspace names stored in `workspaces/index.json` (when `state.json` has no
       `"workspace"` object) must resolve to real human-readable names rather than
       8-char UUID prefixes.
    5. Snapshot caching must serve warm `read_token_usage` calls without re-scanning
       unchanged SQLite streams/documents and invalidate when new turns arrive.
    """
    runtime_home = tmp_path / "runtime_c2"
    state_root = runtime_home / "workspaces"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    import importlib

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)

    # Mock MASO HTTP endpoints: top-level `by_session` (no `data` wrapper) + `/api/sessions`
    monkeypatch.setattr(
        "claude_hub.services.token_usage.local_maso_candidates",
        lambda: ["http://127.0.0.1:19999"],
    )

    import httpx

    class _FakeMasoClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "_FakeMasoClient":
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def get(self, url: str) -> httpx.Response:
            if url.endswith("/api/token-usage"):
                return httpx.Response(
                    200,
                    json={
                        "total": {
                            "prompt_tokens": 50000,
                            "cached_tokens": 40000,
                            "completion_tokens": 2000,
                            "total_tokens": 12000,
                        },
                        "by_session": {
                            "maso-sess-direct": {
                                "prompt_tokens": 30000,
                                "cached_tokens": 25000,
                                "completion_tokens": 1200,
                                "reasoning_tokens": 300,
                                "total_tokens": 6200,
                            },
                            "maso-sess-worker": {
                                "prompt_tokens": 20000,
                                "cached_tokens": 15000,
                                "completion_tokens": 800,
                                "total_tokens": 5800,
                            },
                        },
                    },
                )
            if url.endswith("/api/sessions"):
                return httpx.Response(
                    200,
                    json={
                        "sessions": [
                            {"session_id": "maso-sess-direct", "model": "maso:gemini-4-argon"},
                            {"session_id": "maso-sess-worker", "model": "maso:gpt-6-astra"},
                        ]
                    },
                )
            return httpx.Response(404)

    monkeypatch.setattr("claude_hub.services.token_usage.httpx.AsyncClient", _FakeMasoClient)

    ws_id = "9b6725ac-1111-2222-3333-444455556666"
    # Finding 4: workspaces/index.json holds the human-readable workspace name
    write_document(
        runtime_home / "workspaces" / "index.json",
        {
            "workspaces": [
                {
                    "id": ws_id,
                    "name": "alpha_workspace",
                    "path": "/tmp/alpha_workspace",
                }
            ]
        },
    )

    # Finding 2 & 3: tabs.json includes:
    # - a direct Claude chat with historical cached > input
    # - a direct Cursor chat with uncached input
    # - a direct MASO chat linked via agent_session_id
    # - a shadow tab with `managed_session_id` mirroring the workspace worker session
    # - a subagent tab referenced from dict-keyed `subagents.json`
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-hist-claude",
                    "name": "Historical Claude Chat",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "env": {"CLAUDE_MODEL": "claude-sonnet-4-6"},
                    "created_at": "2026-10-28T16:00:00Z",
                },
                {
                    "id": "tab-cursor-metered",
                    "name": "Cursor Metered Chat",
                    "agent_type": "cursor",
                    "session_kind": "chat",
                    "env": {"CURSOR_MODEL": "claude-3.7-sonnet"},
                    "created_at": "2026-10-28T16:00:00Z",
                },
                {
                    "id": "tab-maso-direct",
                    "name": "MASO Direct Chat",
                    "agent_type": "maso",
                    "session_kind": "chat",
                    "agent_session_id": "maso-sess-direct",
                    "env": {},
                    "created_at": "2026-10-28T16:00:00Z",
                },
                {
                    "id": "tab-shadow-worker",
                    "name": "Managed Worker Shadow Tab",
                    "agent_type": "maso",
                    "session_kind": "chat",
                    "managed_session_id": "ws-worker-maso",
                    "agent_session_id": "maso-sess-worker",
                    "workspace_id": ws_id,
                    "created_at": "2026-10-28T16:00:00Z",
                },
                {
                    "id": "tab-dict-subagent",
                    "name": "Archived Subagent Tab",
                    "agent_type": "codex",
                    "session_kind": "chat",
                    "archived": True,
                    "created_at": "2026-10-28T16:10:00Z",
                },
            ]
        },
    )

    # Finding 3: subagents.json["subagents"] is a DICT keyed by subagent ID with `agent_type`
    write_document(
        runtime_home / "subagents.json",
        {
            "subagents": {
                "sub-uuid-1": {
                    "id": "sub-uuid-1",
                    "name": "Explorer Subagent",
                    "tab_id": "tab-dict-subagent",
                    "parent_tab_id": "tab-hist-claude",
                    "agent_type": "codex",
                    "model": "gpt-5.4-mini",
                    "status": "completed",
                    "created_at": "2026-10-28T16:10:00Z",
                }
            }
        },
    )

    # Finding 3 & 4: state.json has NO `"workspace"` key; reviewer session is shared across
    # 2 tasks with naive local-time timestamps while stream_events use UTC timestamps.
    local_tz = datetime.now().astimezone().tzinfo or timezone.utc
    t1_start_utc = datetime(2026, 10, 28, 16, 0, 0, tzinfo=timezone.utc)
    t1_end_utc = datetime(2026, 10, 28, 16, 40, 0, tzinfo=timezone.utc)
    t2_start_utc = datetime(2026, 10, 28, 17, 0, 0, tzinfo=timezone.utc)
    t2_end_utc = datetime(2026, 10, 28, 17, 40, 0, tzinfo=timezone.utc)
    # Format as naive local ISO strings (matching real workspaces/*/state.json)
    t1_start_naive = t1_start_utc.astimezone(local_tz).replace(tzinfo=None).isoformat()
    t1_end_naive = t1_end_utc.astimezone(local_tz).replace(tzinfo=None).isoformat()
    t2_start_naive = t2_start_utc.astimezone(local_tz).replace(tzinfo=None).isoformat()
    t2_end_naive = t2_end_utc.astimezone(local_tz).replace(tzinfo=None).isoformat()

    write_document(
        state_root / ws_id / "state.json",
        {
            "sessions": [
                {
                    "id": "ws-worker-maso",
                    "workspace_id": ws_id,
                    "tab_id": "tab-shadow-worker",
                    "title": "MASO Worker",
                    "role": "worker",
                    "agent_type": "maso",
                    "status": "ready",
                    "created_at": t1_start_naive,
                },
                {
                    "id": "ws-shared-reviewer",
                    "workspace_id": ws_id,
                    "tab_id": "tab-shared-reviewer",
                    "title": "Shared Reviewer",
                    "role": "reviewer",
                    "agent_type": "codex",
                    "status": "ready",
                    "env": {"CODEX_MODEL": "gpt-5.4"},
                    "created_at": t1_start_naive,
                },
            ],
            "tasks": [
                {
                    "id": "task-1",
                    "workspace_id": ws_id,
                    "title": "First Reviewed Task",
                    "status": "done",
                    "task_mode": "reviewed",
                    "session_id": "ws-worker-maso",
                    "review_session_id": "ws-shared-reviewer",
                    "created_at": t1_start_naive,
                    "started_at": t1_start_naive,
                    "reviewed_at": t1_end_naive,
                    "completed_at": t1_end_naive,
                },
                {
                    "id": "task-2",
                    "workspace_id": ws_id,
                    "title": "Second Reviewed Task",
                    "status": "done",
                    "task_mode": "reviewed",
                    "session_id": "ws-worker-maso",
                    "review_session_id": "ws-shared-reviewer",
                    "created_at": t2_start_naive,
                    "started_at": t2_start_naive,
                    "reviewed_at": t2_end_naive,
                    "completed_at": t2_end_naive,
                },
            ],
        },
    )

    # Finding 1: Historical Claude payload where `input` stored uncached input (1,000)
    # while `cached` was 50,000 and `cache_write` was 2,000 (`cached > input`).
    claude_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-hist-claude")
    await claude_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-hist-claude",
            tab_id="tab-hist-claude",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-hist-claude-1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 1000,
                    "cached": 50000,
                    "cache_write": 2000,
                    "output": 500,
                    "total": 1500,
                    "source": "claude",
                },
            },
            created_at=datetime(2026, 10, 28, 16, 5, 0, tzinfo=timezone.utc),
        )
    )

    # Cursor turn with 10,000 uncached input (must NOT be wiped out by Claude!)
    cursor_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-cursor-metered")
    await cursor_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-cursor-metered",
            tab_id="tab-cursor-metered",
            agent_type=AgentType.CURSOR,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-cursor-1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 12000,
                    "cached": 2000,
                    "output": 400,
                    "total": 10400,
                    "source": "cursor",
                },
            },
            created_at=datetime(2026, 10, 28, 16, 6, 0, tzinfo=timezone.utc),
        )
    )

    # Dict-keyed subagent stream event
    sub_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-dict-subagent")
    await sub_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-dict-subagent",
            tab_id="tab-dict-subagent",
            agent_type=AgentType.CODEX,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-dict-sub-1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 4000,
                    "cached": 3000,
                    "output": 200,
                    "total": 1200,
                    "source": "codex",
                    "model": "gpt-5.4-mini",
                },
            },
            created_at=datetime(2026, 10, 28, 16, 12, 0, tzinfo=timezone.utc),
        )
    )

    # Shared reviewer turn during task-1 window (UTC timestamp vs naive local task window)
    rev_store = AgentStreamStore(ws_id, "ws-shared-reviewer")
    await rev_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="ws-shared-reviewer",
            tab_id="tab-shared-reviewer",
            agent_type=AgentType.CODEX,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="generic-turn-without-task-id",
            payload={
                "status": "completed",
                "usage": {
                    "input": 8000,
                    "cached": 6000,
                    "output": 300,
                    "total": 2300,
                    "source": "codex",
                    "model": "gpt-5.4",
                },
            },
            created_at=datetime(2026, 10, 28, 16, 20, 0, tzinfo=timezone.utc),
        )
    )

    res = await read_token_usage(include_archived=True)

    # 1. Verify Finding 1: Historical Claude `input >= cached` and additive `uncached_input > 0`
    claude_prov = next(p for p in res.by_provider if p.provider == "claude")
    assert claude_prov.usage.input == 53000  # 1000 uncached + 50000 cached + 2000 cache_write
    assert claude_prov.usage.cached == 50000
    assert claude_prov.usage.uncached_input == 1000
    assert res.totals.input >= res.totals.cached
    assert res.totals.uncached_input == (
        1000  # Claude
        + 10000  # Cursor
        + 5000  # MASO direct (30000 - 25000)
        + 5000  # MASO worker (20000 - 15000)
        + 1000  # Dict subagent (4000 - 3000)
        + 2000  # Shared reviewer (8000 - 6000)
    )
    assert res.totals.total == res.totals.uncached_input + res.totals.output

    # 2. Verify Finding 2: MASO top-level by_session & /api/sessions model resolution, no shadow duplicate
    maso_prov = next(p for p in res.by_provider if p.provider == "maso")
    assert maso_prov.chats == 2  # direct + workspace worker (shadow tab deduplicated!)
    assert maso_prov.metered_turns == 2
    assert maso_prov.usage.total == 6200 + 5800
    maso_models = {m.model for m in res.by_model if m.provider == "maso"}
    assert maso_models == {"maso:gemini-4-argon", "maso:gpt-6-astra"}

    # 3. Verify Finding 3: Dict subagents.json & timezone-aware reviewer task matching
    child_kinds = {c.kind for c in res.child_agents}
    assert "hub_subagent" in child_kinds
    assert "task_reviewer" in child_kinds
    assert res.child_totals.total == 1200 + 2300  # subagent (1200) + reviewer (2300)
    t1_summary = next(t for t in res.by_task if t.task_id == "task-1")
    assert t1_summary.reviewer_usage.total == 2300

    # 4. Verify Finding 4: Workspace name resolved from workspaces/index.json
    assert all(t.workspace_name == "alpha_workspace" for t in res.by_task)

    # 5. Verify Finding 5: Snapshot cache hit returns identical snapshot, and invalidates on new turn
    res_warm = await read_token_usage(include_archived=True)
    assert res_warm.as_of == res.as_of
    await cursor_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-cursor-metered",
            tab_id="tab-cursor-metered",
            agent_type=AgentType.CURSOR,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-cursor-2",
            payload={
                "status": "completed",
                "usage": {
                    "input": 500,
                    "cached": 0,
                    "output": 100,
                    "total": 600,
                    "source": "cursor",
                },
            },
            created_at=datetime(2026, 10, 28, 18, 0, 0, tzinfo=timezone.utc),
        )
    )
    res_after = await read_token_usage(include_archived=True)
    assert res_after.totals.total == res.totals.total + 600


@pytest.mark.asyncio
async def test_cycle3_regressions_by_task_shared_initiator_review_bounds_and_by_chat_rollup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Synthetic regression suite covering all Cycle-3 review findings:
    1. Shared resident worker session with MASO session-level lump-sum backfill and 0
       per-turn stream events must NOT clone its lifetime total onto multiple tasks;
       instead, each shared task reports 0 metered usage with an honest coverage_note.
    2. Dedicated 1-task worker session (`shared_count == 1`, `surface == "workspace_session"`)
       WITH MASO session-level backfill still attributes its usage to its single task.
    3. Initiator Chat tab (`role == "initiator"`, `execution_ref.session_id`) with MASO
       session-level backfill must NEVER dump its lifetime Chat tab total onto tasks
       created from that Chat tab.
    4. Tasks in `status == "review"` (`completed_at == None`, bounded by
       `human_acceptance_requested_at` / `review_completed_at`) must bound `end_dt` and
       must not swallow later turns or unrelated `source_tab_id` subagents.
    5. `by_chat` must keep parent chats that have 0 direct turns when they have nonzero
       attached child sessions (including children linked only via `tabs.json`
       `parent_tab_id`), and must emit orphan child sessions whose `parent_chat_id`
       was deleted, so `sum(c.usage.total for c in res.by_chat) == res.totals.total`.
    """
    runtime_home = tmp_path / "runtime_c3"
    state_root = runtime_home / "workspaces"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    import importlib

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)
    monkeypatch.setattr(
        "claude_hub.services.token_usage.local_maso_candidates",
        lambda: ["http://127.0.0.1:19998"],
    )

    import httpx

    class _FakeMasoClientC3:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "_FakeMasoClientC3":
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def get(self, url: str) -> httpx.Response:
            if url.endswith("/api/token-usage"):
                return httpx.Response(
                    200,
                    json={
                        "by_session": {
                            "maso-shared-worker": {
                                "prompt_tokens": 100000,
                                "cached_tokens": 90000,
                                "completion_tokens": 1180,
                                "total_tokens": 11180,
                            },
                            "maso-dedicated-worker": {
                                "prompt_tokens": 20000,
                                "cached_tokens": 16000,
                                "completion_tokens": 500,
                                "total_tokens": 4500,
                            },
                            "maso-initiator-chat": {
                                "prompt_tokens": 500000,
                                "cached_tokens": 435000,
                                "completion_tokens": 4170,
                                "total_tokens": 69170,
                            },
                        }
                    },
                )
            if url.endswith("/api/sessions"):
                return httpx.Response(
                    200,
                    json={
                        "sessions": [
                            {"session_id": "maso-shared-worker", "model": "maso:seed-stable"},
                            {"session_id": "maso-dedicated-worker", "model": "maso:seed-stable"},
                            {"session_id": "maso-initiator-chat", "model": "maso:gpt-6-astra"},
                        ]
                    },
                )
            return httpx.Response(404)

    monkeypatch.setattr("claude_hub.services.token_usage.httpx.AsyncClient", _FakeMasoClientC3)

    ws_id = "ws-c3-accounting"
    write_document(
        runtime_home / "workspaces" / "index.json",
        {"workspaces": [{"id": ws_id, "name": "beta_workspace"}]},
    )

    # Tabs:
    # - `tab-initiator`: multi-turn user Chat tab with 69,170 MASO tokens
    # - `tab-zero-turn-parent`: parent chat with 0 direct turns
    # - `tab-child-via-tabs-only`: child linked to `tab-zero-turn-parent` ONLY via `tabs.json` `parent_tab_id`
    # - `tab-orphan-child`: child whose `parent_tab_id` points to a deleted parent tab (`tab-deleted-parent`)
    # - `tab-unrelated-sub`: subagent spawned on `tab-initiator` without `parent_task_id`
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-initiator",
                    "name": "Initiator Multi-Turn Chat",
                    "agent_type": "maso",
                    "session_kind": "chat",
                    "agent_session_id": "maso-initiator-chat",
                    "created_at": "2026-10-28T10:00:00Z",
                },
                {
                    "id": "tab-zero-turn-parent",
                    "name": "Zero Direct Turn Parent Chat",
                    "agent_type": "codex",
                    "session_kind": "chat",
                    "created_at": "2026-10-28T10:00:00Z",
                },
                {
                    "id": "tab-child-via-tabs-only",
                    "name": "Child Linked Via Tabs Only",
                    "agent_type": "codex",
                    "session_kind": "chat",
                    "parent_tab_id": "tab-zero-turn-parent",
                    "created_at": "2026-10-28T10:05:00Z",
                },
                {
                    "id": "tab-orphan-child",
                    "name": "Orphan Child With Deleted Parent",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "parent_tab_id": "tab-deleted-parent",
                    "created_at": "2026-10-28T10:10:00Z",
                },
                {
                    "id": "tab-unrelated-sub",
                    "name": "Unrelated Initiator Subagent",
                    "agent_type": "codex",
                    "session_kind": "chat",
                    "parent_tab_id": "tab-initiator",
                    "created_at": "2026-10-28T12:30:00Z",
                },
            ]
        },
    )
    write_document(runtime_home / "subagents.json", {"subagents": {}})

    write_document(
        state_root / ws_id / "state.json",
        {
            "sessions": [
                {
                    "id": "sess-shared-maso",
                    "workspace_id": ws_id,
                    "tab_id": "tab-shared-maso",
                    "title": "Shared MASO Resident",
                    "role": "worker",
                    "agent_type": "maso",
                    "agent_session_id": "maso-shared-worker",
                    "status": "ready",
                    "created_at": "2026-10-28T09:00:00Z",
                },
                {
                    "id": "sess-dedicated-maso",
                    "workspace_id": ws_id,
                    "tab_id": "tab-dedicated-maso",
                    "title": "Dedicated MASO Worker",
                    "role": "worker",
                    "agent_type": "maso",
                    "agent_session_id": "maso-dedicated-worker",
                    "status": "ready",
                    "created_at": "2026-10-28T09:00:00Z",
                },
                {
                    "id": "sess-shared-codex",
                    "workspace_id": ws_id,
                    "tab_id": "tab-shared-codex",
                    "title": "Shared Codex Worker",
                    "role": "worker",
                    "agent_type": "codex",
                    "status": "ready",
                    "created_at": "2026-10-28T09:00:00Z",
                },
            ],
            "tasks": [
                # Task A & B share `sess-shared-maso` (which only has session-level MASO backfill)
                {
                    "id": "task-shared-a",
                    "workspace_id": ws_id,
                    "title": "Shared MASO Task A",
                    "status": "done",
                    "session_id": "sess-shared-maso",
                    "created_at": "2026-10-28T10:00:00Z",
                    "started_at": "2026-10-28T10:00:00Z",
                    "completed_at": "2026-10-28T10:30:00Z",
                },
                {
                    "id": "task-shared-b",
                    "workspace_id": ws_id,
                    "title": "Shared MASO Task B",
                    "status": "done",
                    "session_id": "sess-shared-maso",
                    "created_at": "2026-10-28T11:00:00Z",
                    "started_at": "2026-10-28T11:00:00Z",
                    "completed_at": "2026-10-28T11:30:00Z",
                },
                # Dedicated 1-task session with MASO backfill
                {
                    "id": "task-dedicated",
                    "workspace_id": ws_id,
                    "title": "Dedicated MASO Task",
                    "status": "done",
                    "session_id": "sess-dedicated-maso",
                    "created_at": "2026-10-28T10:00:00Z",
                    "started_at": "2026-10-28T10:00:00Z",
                    "completed_at": "2026-10-28T10:30:00Z",
                },
                # Two initiator tasks referencing the same multi-turn user Chat tab (`terminal-tab-tab-initiator`)
                {
                    "id": "task-init-1",
                    "workspace_id": ws_id,
                    "title": "Initiator Task 1",
                    "status": "done",
                    "execution_control": "initiator",
                    "execution_ref": {"session_id": "terminal-tab-tab-initiator"},
                    "source": {"tab_id": "tab-initiator"},
                    "created_at": "2026-10-28T10:00:00Z",
                    "started_at": "2026-10-28T10:00:00Z",
                    "completed_at": "2026-10-28T10:20:00Z",
                },
                {
                    "id": "task-init-2",
                    "workspace_id": ws_id,
                    "title": "Initiator Task 2",
                    "status": "done",
                    "execution_control": "initiator",
                    "execution_ref": {"session_id": "terminal-tab-tab-initiator"},
                    "source": {"tab_id": "tab-initiator"},
                    "created_at": "2026-10-28T11:00:00Z",
                    "started_at": "2026-10-28T11:00:00Z",
                    "completed_at": "2026-10-28T11:20:00Z",
                },
                # Task in `status == "review"` (`completed_at == None`, bounded by `human_acceptance_requested_at`)
                # on `sess-shared-codex`, plus `source.tab_id == "tab-initiator"`
                {
                    "id": "task-review-bounded",
                    "workspace_id": ws_id,
                    "title": "Unaccepted Review Task",
                    "status": "review",
                    "execution_control": "workspace",
                    "session_id": "sess-shared-codex",
                    "source": {"tab_id": "tab-initiator"},
                    "created_at": "2026-10-28T12:00:00Z",
                    "started_at": "2026-10-28T12:00:00Z",
                    "review_completed_at": "2026-10-28T12:15:00Z",
                    "human_acceptance_requested_at": "2026-10-28T12:15:00Z",
                    "updated_at": "2026-10-28T12:15:00Z",
                },
                # Later task on `sess-shared-codex`
                {
                    "id": "task-later-codex",
                    "workspace_id": ws_id,
                    "title": "Later Codex Task",
                    "status": "working",
                    "execution_control": "workspace",
                    "session_id": "sess-shared-codex",
                    "created_at": "2026-10-28T13:00:00Z",
                    "started_at": "2026-10-28T13:00:00Z",
                },
            ],
        },
    )

    # Stream events:
    # 1. Child linked via tabs.json only (1,500 effective)
    child_tabs_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-child-via-tabs-only")
    await child_tabs_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-child-via-tabs-only",
            tab_id="tab-child-via-tabs-only",
            agent_type=AgentType.CODEX,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-child-tabs-1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 3000,
                    "cached": 2000,
                    "output": 500,
                    "total": 1500,
                    "source": "codex",
                },
            },
            created_at=datetime(2026, 10, 28, 10, 6, 0, tzinfo=timezone.utc),
        )
    )

    # 2. Orphan child whose parent was deleted (900 effective)
    orphan_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-orphan-child")
    await orphan_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-orphan-child",
            tab_id="tab-orphan-child",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-orphan-1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 2000,
                    "cached": 1300,
                    "output": 200,
                    "total": 900,
                    "source": "claude",
                },
            },
            created_at=datetime(2026, 10, 28, 10, 12, 0, tzinfo=timezone.utc),
        )
    )

    # 3. Unrelated subagent on tab-initiator at 12:35 (700 effective)
    unrelated_sub_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-unrelated-sub")
    await unrelated_sub_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-unrelated-sub",
            tab_id="tab-unrelated-sub",
            agent_type=AgentType.CODEX,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-unrelated-sub-1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 1500,
                    "cached": 1000,
                    "output": 200,
                    "total": 700,
                    "source": "codex",
                },
            },
            created_at=datetime(2026, 10, 28, 12, 35, 0, tzinfo=timezone.utc),
        )
    )

    # 4. Turns on `sess-shared-codex`:
    # - Turn 1 at 12:10 (inside `task-review-bounded` window [12:00, 12:15]): 2,000 effective
    # - Turn 2 at 13:10 (after `task-review-bounded` ended at 12:15, inside `task-later-codex`): 3,500 effective
    codex_ws_store = AgentStreamStore(ws_id, "sess-shared-codex")
    await codex_ws_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="sess-shared-codex",
            tab_id="tab-shared-codex",
            agent_type=AgentType.CODEX,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-codex-1210",
            payload={
                "status": "completed",
                "usage": {
                    "input": 5000,
                    "cached": 3500,
                    "output": 500,
                    "total": 2000,
                    "source": "codex",
                },
            },
            created_at=datetime(2026, 10, 28, 12, 10, 0, tzinfo=timezone.utc),
        )
    )
    await codex_ws_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="sess-shared-codex",
            tab_id="tab-shared-codex",
            agent_type=AgentType.CODEX,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-codex-1310",
            payload={
                "status": "completed",
                "usage": {
                    "input": 8000,
                    "cached": 5500,
                    "output": 1000,
                    "total": 3500,
                    "source": "codex",
                },
            },
            created_at=datetime(2026, 10, 28, 13, 10, 0, tzinfo=timezone.utc),
        )
    )

    res = await read_token_usage(include_archived=True)
    tasks_by_id = {t.task_id: t for t in res.by_task}

    # Check 1: Shared MASO session without per-turn events must NOT clone 11,180 across task-shared-a/b
    assert tasks_by_id["task-shared-a"].usage.total == 0
    assert tasks_by_id["task-shared-a"].coverage == "unavailable"
    assert "cannot split per task" in tasks_by_id["task-shared-a"].coverage_note
    assert tasks_by_id["task-shared-b"].usage.total == 0
    assert tasks_by_id["task-shared-b"].coverage == "unavailable"

    # Check 2: Dedicated 1-task MASO worker session STILL attributes its 4,500 backfill
    assert tasks_by_id["task-dedicated"].usage.total == 4500
    assert tasks_by_id["task-dedicated"].coverage == "complete"

    # Check 3: Initiator Chat tab (`terminal-tab-tab-initiator`) must NOT clone 69,170 onto task-init-1/2
    assert tasks_by_id["task-init-1"].usage.total == 0
    assert tasks_by_id["task-init-2"].usage.total == 0

    # Check 4: `status == "review"` task (`task-review-bounded`) is bounded at 12:15 and does NOT
    # swallow the 13:10 turn (3,500) or the unrelated `tab-initiator` subagent (700)
    assert tasks_by_id["task-review-bounded"].usage.total == 2000
    assert tasks_by_id["task-review-bounded"].child_usage.total == 0
    assert tasks_by_id["task-later-codex"].usage.total == 3500

    # Check 5: `by_chat` keeps 0-turn parent (`tab-zero-turn-parent`) with its `tabs.json`-linked child (1,500),
    # emits orphan child (`tab-orphan-child`, 900), and `sum(by_chat) == totals`
    chats_by_id = {c.chat_id: c for c in res.by_chat}
    assert "tab-zero-turn-parent" in chats_by_id
    assert chats_by_id["tab-zero-turn-parent"].main_usage.total == 0
    assert chats_by_id["tab-zero-turn-parent"].child_usage.total == 1500
    assert chats_by_id["tab-zero-turn-parent"].usage.total == 1500
    assert "tab-orphan-child" in chats_by_id
    assert chats_by_id["tab-orphan-child"].usage.total == 900
    assert sum(c.usage.total for c in res.by_chat) == res.totals.total
    assert sum(c.usage.input for c in res.by_chat) == res.totals.input


@pytest.mark.asyncio
async def test_daily_time_series_and_time_range_filtering_today_7d_30d_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify daily bucketed time-series and time-range filtering (today, 7d, 30d, all)
    with Asia/Shanghai timezone boundaries and non-leaking MASO backfill."""
    from claude_hub.api.token_usage import get_token_usage
    from claude_hub.models import User

    runtime_home = tmp_path / "runtime_daily"
    state_root = runtime_home / "workspaces"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    import importlib

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)
    monkeypatch.setattr("claude_hub.services.token_usage.local_maso_candidates", lambda: [])

    ws_id = "ws-daily-range"
    write_document(
        runtime_home / "workspaces" / "index.json",
        {"workspaces": [{"id": ws_id, "name": "analytics_ws"}]},
    )
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-daily-chat",
                    "name": "Daily Analytics Chat",
                    "agent_type": "codex",
                    "session_kind": "chat",
                    "env": {"CODEX_MODEL": "gpt-5.4"},
                    "created_at": "2026-10-01T00:00:00Z",
                },
                {
                    "id": "tab-historical-chat",
                    "name": "Old Archive Chat",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "env": {"CLAUDE_MODEL": "claude-sonnet-4-6"},
                    "created_at": "2026-10-01T00:00:00Z",
                },
            ]
        },
    )
    write_document(runtime_home / "subagents.json", {"subagents": {}})
    write_document(
        state_root / ws_id / "state.json",
        {
            "sessions": [
                {
                    "id": "sess-worker-daily",
                    "workspace_id": ws_id,
                    "tab_id": "tab-worker-daily",
                    "title": "Daily Worker",
                    "role": "worker",
                    "agent_type": "maso",
                    "status": "ready",
                    "env": {"MASO_MODEL": "kimi-k2.5"},
                    "created_at": "2026-11-26T08:00:00Z",
                }
            ],
            "tasks": [
                {
                    "id": "task-recent-7d",
                    "workspace_id": ws_id,
                    "title": "7d Feature Task",
                    "status": "done",
                    "session_id": "sess-worker-daily",
                    "created_at": "2026-11-26T08:00:00Z",
                    "started_at": "2026-11-26T08:00:00Z",
                    "completed_at": "2026-11-26T12:00:00Z",
                }
            ],
        },
    )

    chat_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-daily-chat")
    hist_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-historical-chat")
    worker_store = AgentStreamStore(ws_id, "sess-worker-daily")

    # 1. Turn 45 days before 2026-11-29 (2026-10-15 UTC) -> only in 'all' (effective: 5,000)
    await hist_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-historical-chat",
            tab_id="tab-historical-chat",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-45d-ago",
            payload={
                "status": "completed",
                "usage": {
                    "input": 10000,
                    "cached": 6000,
                    "output": 1000,
                    "total": 5000,
                    "source": "claude",
                    "model": "claude-sonnet-4-6",
                },
            },
            created_at=datetime(2026, 10, 15, 10, 0, tzinfo=timezone.utc),
        )
    )

    # 2. Turn 15 days before 2026-11-29 (2026-11-14 UTC) -> in '30d' and 'all' (effective: 3,000)
    await chat_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-daily-chat",
            tab_id="tab-daily-chat",
            agent_type=AgentType.CODEX,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-15d-ago",
            payload={
                "status": "completed",
                "usage": {
                    "input": 6000,
                    "cached": 3500,
                    "output": 500,
                    "total": 3000,
                    "source": "codex",
                    "model": "gpt-5.4",
                },
            },
            created_at=datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc),
        )
    )

    # 3. Worker turn 3 days before 2026-11-29 (2026-11-26 UTC) -> in '7d', '30d', 'all' (effective: 2,000)
    await worker_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="sess-worker-daily",
            tab_id="tab-worker-daily",
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="dispatch:task-recent-7d:1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 4000,
                    "cached": 2400,
                    "output": 400,
                    "total": 2000,
                    "source": "maso",
                    "model": "kimi-k2.5",
                },
            },
            created_at=datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc),
        )
    )

    # 4. Turn on 2026-11-28 17:30 UTC == 2026-11-29 01:30 Asia/Shanghai (Today in UTC+8!) -> effective: 1,200
    await chat_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-daily-chat",
            tab_id="tab-daily-chat",
            agent_type=AgentType.CODEX,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-today-shanghai",
            payload={
                "status": "completed",
                "usage": {
                    "input": 2500,
                    "cached": 1500,
                    "output": 200,
                    "total": 1200,
                    "source": "codex",
                    "model": "gpt-5.4",
                },
            },
            created_at=datetime(2026, 11, 28, 17, 30, tzinfo=timezone.utc),
        )
    )

    res_all = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")
    assert res_all.time_range == "all"
    assert res_all.today_date == "2026-11-29"
    # Today in Asia/Shanghai (2026-11-29) includes the 2026-11-28T17:30Z turn (01:30 CST)
    assert res_all.today_totals.total == 1200
    assert res_all.today_turns == 1
    assert res_all.today_models == 1

    # Verify all four precomputed windows
    assert set(res_all.windows.keys()) == {"today", "7d", "30d", "all"}
    assert res_all.windows["today"].totals.total == 1200
    assert res_all.windows["7d"].totals.total == 1200 + 2000
    assert res_all.windows["30d"].totals.total == 1200 + 2000 + 3000
    assert res_all.windows["all"].totals.total == 1200 + 2000 + 3000 + 5000

    # Verify daily series bucket lengths and sum invariants
    assert len(res_all.windows["today"].daily_series) == 1
    assert len(res_all.windows["7d"].daily_series) == 7
    assert len(res_all.windows["30d"].daily_series) == 30
    assert (
        sum(pt.usage.total for pt in res_all.windows["7d"].daily_series)
        == res_all.windows["7d"].totals.total
    )
    assert (
        sum(pt.usage.total for pt in res_all.windows["30d"].daily_series)
        == res_all.windows["30d"].totals.total
    )
    assert (
        sum(pt.usage.total for pt in res_all.windows["all"].daily_series)
        == res_all.windows["all"].totals.total
    )

    # Verify filtered API call (`range=7d`) returns 7d top-level totals while preserving `today_totals`
    res_7d = await get_token_usage(
        workspace_id=None,
        chat_id=None,
        task_id=None,
        include_archived=True,
        time_range=None,
        range_alias="7d",
        tz="Asia/Shanghai",
        utc_offset_minutes=None,
        as_of_date="2026-11-29",
        current_user=User(open_id="u-test", name="tester", email="tester@example.com"),
    )
    assert res_7d.time_range == "7d"
    assert res_7d.totals.total == 3200
    assert res_7d.today_totals.total == 1200
    assert len(res_7d.daily_series) == 7
    assert len(res_7d.by_task) == 1
    assert res_7d.by_task[0].task_id == "task-recent-7d"
    # Old archive chat (45d ago) must not appear in 7d by_chat
    assert {c.chat_id for c in res_7d.by_chat} == {"tab-daily-chat", "tab-worker-daily"}


@pytest.mark.asyncio
async def test_maso_cumulative_backfill_does_not_migrate_to_today_or_daily_buckets_on_new_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test: when a MASO session has historical un-timestamped cumulative backfill
    in MASO /api/token-usage and receives a new metered turn today, the historical backfill
    must remain in 'all' without migrating into 'today', bounded windows ('7d', '30d'), or
    daily_series buckets."""
    import importlib

    import httpx

    runtime_home = tmp_path / "runtime_maso_crossday"
    state_root = runtime_home / "workspaces"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)
    monkeypatch.setattr(
        "claude_hub.services.token_usage.local_maso_candidates",
        lambda: ["http://127.0.0.1:18999"],
    )

    class _FakeMasoCrossDayClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "_FakeMasoCrossDayClient":
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def get(self, url: str) -> httpx.Response:
            if url.endswith("/api/token-usage"):
                return httpx.Response(
                    200,
                    json={
                        "by_session": {
                            # Cumulative lifetime total: 50,000 effective (40,000 uncached + 10,000 output)
                            # Recorded turns below sum to 3,000 (2,000 10d ago + 1,000 today),
                            # leaving 47,000 of un-timestamped historical backfill.
                            "maso-crossday-sid": {
                                "prompt_tokens": 100000,
                                "cached_tokens": 60000,
                                "completion_tokens": 10000,
                                "total_tokens": 50000,
                            }
                        }
                    },
                )
            if url.endswith("/api/sessions"):
                return httpx.Response(
                    200,
                    json={
                        "sessions": [{"session_id": "maso-crossday-sid", "model": "maso:kimi-k2.5"}]
                    },
                )
            return httpx.Response(404)

    monkeypatch.setattr(
        "claude_hub.services.token_usage.httpx.AsyncClient", _FakeMasoCrossDayClient
    )

    write_document(runtime_home / "workspaces" / "index.json", {"workspaces": []})
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-maso-crossday",
                    "name": "Cross-Day MASO Session",
                    "agent_type": "maso",
                    "session_kind": "chat",
                    "agent_session_id": "maso-crossday-sid",
                    "created_at": "2026-10-01T00:00:00Z",
                }
            ]
        },
    )
    write_document(runtime_home / "subagents.json", {"subagents": {}})

    maso_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-maso-crossday")
    # 1. Recorded turn 10 days ago (2026-11-19 UTC -> in 30d and all, NOT in 7d or today): 2,000 effective
    await maso_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-maso-crossday",
            tab_id="tab-maso-crossday",
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-10d-ago",
            payload={
                "status": "completed",
                "usage": {
                    "input": 4000,
                    "cached": 2500,
                    "output": 500,
                    "total": 2000,
                    "source": "maso",
                    "model": "maso:kimi-k2.5",
                },
            },
            created_at=datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc),
        )
    )
    # 2. New metered turn today (2026-11-29 UTC): 1,000 effective
    await maso_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-maso-crossday",
            tab_id="tab-maso-crossday",
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-today",
            payload={
                "status": "completed",
                "usage": {
                    "input": 2000,
                    "cached": 1200,
                    "output": 200,
                    "total": 1000,
                    "source": "maso",
                    "model": "maso:kimi-k2.5",
                },
            },
            created_at=datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc),
        )
    )

    res = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")

    # All-time totals preserve the full 50,000 cumulative MASO total (3,000 metered + 47,000 backfill)
    assert res.windows["all"].totals.total == 50000
    assert res.totals.total == 50000

    # Today and bounded windows MUST NOT absorb the 47,000 un-timestamped historical backfill!
    assert res.today_totals.total == 1000
    assert res.windows["today"].totals.total == 1000
    assert res.windows["7d"].totals.total == 1000
    assert res.windows["30d"].totals.total == 3000

    # Daily trend buckets only reflect dated turns (1,000 on 2026-11-29, 2,000 on 2026-11-19)
    today_bucket = next(pt for pt in res.windows["7d"].daily_series if pt.date == "2026-11-29")
    assert today_bucket.usage.total == 1000
    assert sum(pt.usage.total for pt in res.windows["7d"].daily_series) == 1000
    assert sum(pt.usage.total for pt in res.windows["30d"].daily_series) == 3000
    assert sum(pt.usage.total for pt in res.windows["all"].daily_series) == 3000
