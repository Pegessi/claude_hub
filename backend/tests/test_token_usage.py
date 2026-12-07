import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from claude_hub.models import AgentStreamEvent, AgentStreamEventType, AgentType
from claude_hub.models.agent_stream import (
    combine_turn_usage_breakdown,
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
                    "last": {
                        "inputTokens": 1000,
                        "cachedInputTokens": 400,
                        "outputTokens": 50,
                    },
                    "total": {
                        "inputTokens": 1000,
                        "cachedInputTokens": 400,
                        "outputTokens": 50,
                    },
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
                    "last": {
                        "inputTokens": 1200,
                        "cachedInputTokens": 900,
                        "outputTokens": 70,
                    },
                    "total": {
                        "inputTokens": 2200,
                        "cachedInputTokens": 1300,
                        "outputTokens": 120,
                    },
                },
            },
        },
        ctx1,
    )
    done1 = adapter.normalize_line(
        {
            "method": "turn/completed",
            "params": {
                "threadId": "main-thread",
                "turn": {"id": "t1", "status": "completed"},
            },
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
                    "last": {
                        "inputTokens": 500,
                        "cachedInputTokens": 200,
                        "outputTokens": 30,
                    },
                    "total": {
                        "inputTokens": 2700,
                        "cachedInputTokens": 1500,
                        "outputTokens": 150,
                    },
                },
            },
        },
        ctx2,
    )
    done2 = adapter.normalize_line(
        {
            "method": "turn/completed",
            "params": {
                "threadId": "main-thread",
                "turn": {"id": "t2", "status": "completed"},
            },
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
                            {
                                "session_id": "maso-sess-direct",
                                "model": "maso:model-alpha",
                            },
                            {
                                "session_id": "maso-sess-worker",
                                "model": "maso:model-beta",
                            },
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
    assert maso_models == {"maso:model-alpha", "maso:model-beta"}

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
                            {
                                "session_id": "maso-shared-worker",
                                "model": "maso:model-gamma",
                            },
                            {
                                "session_id": "maso-dedicated-worker",
                                "model": "maso:model-gamma",
                            },
                            {
                                "session_id": "maso-initiator-chat",
                                "model": "maso:model-beta",
                            },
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
                        "sessions": [
                            {
                                "session_id": "maso-crossday-sid",
                                "model": "maso:kimi-k2.5",
                            }
                        ]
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

    # All-time and 30d totals preserve the full 50,000 cumulative MASO total
    # (3,000 metered + 47,000 residual distributed proportionally across the 2 dated turns:
    # turn 1 on 2026-11-19 had 4,500 gross vs turn 2 on 2026-11-29 had 2,200 gross)
    assert res.windows["all"].totals.total == 50000
    assert res.totals.total == 50000
    assert res.windows["30d"].totals.total == 50000

    # Daily trend buckets sum to the full 50,000 across the 30d and all windows,
    # and 7d / today match the 2026-11-29 turn's share of the session total
    today_bucket = next(pt for pt in res.windows["7d"].daily_series if pt.date == "2026-11-29")
    assert res.today_totals.total == today_bucket.usage.total
    assert res.windows["today"].totals.total == today_bucket.usage.total
    assert res.windows["7d"].totals.total == today_bucket.usage.total
    assert sum(pt.usage.total for pt in res.windows["7d"].daily_series) == today_bucket.usage.total
    assert sum(pt.usage.total for pt in res.windows["30d"].daily_series) == 50000
    assert sum(pt.usage.total for pt in res.windows["all"].daily_series) == 50000


@pytest.mark.asyncio
async def test_per_turn_enrichment_for_maso_cursor_claude_codex_and_retired_reviewers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify multi-provider daily attribution and enrichment:
    1. MASO sessions with unmetered completed turns distribute session backfill across
       those dated turns so Today / 7d / 30d / daily_series reflect true MASO usage.
    2. Cursor ACP sessions with unmetered completed turns recover per-turn usage from
       Cursor's local SQLite store (`store.db` `latestRootBlobId` `token_details`).
    3. Retired workspace reviewer sessions (removed from `state.json["sessions"]` after
       retirement) are reconstructed from `streams_by_session` and attributed to their tasks.
    4. Provider, model, chat, task, and child-agent breakdowns sort by `gross_total` first.
    """
    import importlib
    import sqlite3

    import httpx

    runtime_home = tmp_path / "runtime_enrichment"
    state_root = runtime_home / "workspaces"
    fake_home = tmp_path / "fake_home"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    fake_home.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)
    enr_mod = importlib.import_module("claude_hub.services.token_usage_enrichment")
    monkeypatch.setattr(enr_mod, "_CURSOR_STORE_INDEX_CACHE", (0.0, {}))
    monkeypatch.setattr(enr_mod, "_CURSOR_SESSION_USAGE_CACHE", {})
    monkeypatch.setattr(
        "claude_hub.services.token_usage.local_maso_candidates",
        lambda: ["http://127.0.0.1:18998"],
    )

    # Create a Cursor SQLite `store.db` with `latestRootBlobId` containing field 5 (token_details.used_tokens = 20000)
    # and field 8 (1 turn blob ID).
    cursor_asid = "cursor-acp-sess-1"
    cursor_db_dir = fake_home / ".cursor" / "acp-sessions" / cursor_asid
    cursor_db_dir.mkdir(parents=True)
    cursor_db_path = cursor_db_dir / "store.db"
    conn = sqlite3.connect(str(cursor_db_path))
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
    root_id = "aa" * 32
    turn_id_hex = "bb" * 32
    meta_json = (
        json.dumps({"agentId": cursor_asid, "latestRootBlobId": root_id}).encode("utf-8").hex()
    )
    conn.execute("INSERT INTO meta VALUES ('0', ?)", (meta_json,))
    # Protobuf bytes:
    # field 5 (wire 2, tag 0x2a): len 3, subfield 1 (tag 0x08) = 20000 (varint 0xa0 0x9c 0x01) -> len=4: 0x2a 0x04 0x08 0xa0 0x9c 0x01
    # field 8 (wire 2, tag 0x42): len 32 (0x20) + 32 bytes
    root_blob = b"\x2a\x04\x08\xa0\x9c\x01\x42\x20" + bytes.fromhex(turn_id_hex)
    conn.execute("INSERT INTO blobs VALUES (?, ?)", (root_id, root_blob))
    conn.commit()
    conn.close()

    class _FakeMasoEnrichClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "_FakeMasoEnrichClient":
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def get(self, url: str) -> httpx.Response:
            if url.endswith("/api/token-usage"):
                return httpx.Response(
                    200,
                    json={
                        "by_session": {
                            "maso-unmetered-turns-sid": {
                                "prompt_tokens": 90000,
                                "cached_tokens": 80000,
                                "completion_tokens": 2000,
                                "total_tokens": 12000,
                            }
                        }
                    },
                )
            if url.endswith("/api/sessions"):
                return httpx.Response(
                    200,
                    json={
                        "sessions": [
                            {
                                "session_id": "maso-unmetered-turns-sid",
                                "model": "maso:model-alpha",
                                "updated_at": 1795948800.0,
                            }
                        ]
                    },
                )
            return httpx.Response(404)

    monkeypatch.setattr("claude_hub.services.token_usage.httpx.AsyncClient", _FakeMasoEnrichClient)

    ws_id = "ws-enrich-1"
    write_document(
        runtime_home / "workspaces" / "index.json",
        {"workspaces": [{"id": ws_id, "name": "enrich_ws"}]},
    )
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-maso-turns",
                    "name": "MASO Unmetered Turns Chat",
                    "agent_type": "maso",
                    "session_kind": "chat",
                    "agent_session_id": "maso-unmetered-turns-sid",
                    "created_at": "2026-11-28T00:00:00Z",
                },
                {
                    "id": "tab-cursor-acp",
                    "name": "Cursor ACP Chat",
                    "agent_type": "cursor",
                    "session_kind": "chat",
                    "agent_session_id": cursor_asid,
                    "env": {"CURSOR_MODEL": "claude-4.5-sonnet"},
                    "created_at": "2026-11-29T00:00:00Z",
                },
            ]
        },
    )
    write_document(runtime_home / "subagents.json", {"subagents": {}})
    # Note: `retired-reviewer-1` is referenced by `task-with-retired-rev` in `tasks`,
    # but is NO LONGER in `sessions` (simulating reviewer retirement).
    write_document(
        state_root / ws_id / "state.json",
        {
            "sessions": [],
            "tasks": [
                {
                    "id": "task-with-retired-rev",
                    "workspace_id": ws_id,
                    "title": "Task With Retired Reviewer",
                    "status": "done",
                    "task_mode": "reviewed",
                    "review_session_id": "retired-reviewer-1",
                    "created_at": "2026-11-29T01:00:00Z",
                    "started_at": "2026-11-29T01:00:00Z",
                    "reviewed_at": "2026-11-29T02:00:00Z",
                    "completed_at": "2026-11-29T02:00:00Z",
                }
            ],
        },
    )

    # 1. MASO session has 2 unmetered completed turns: one on 2026-11-28 and one on 2026-11-29
    maso_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-maso-turns")
    await maso_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-maso-turns",
            tab_id="tab-maso-turns",
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="maso-turn-yest",
            payload={"status": "completed"},
            created_at=datetime(2026, 11, 28, 6, 0, tzinfo=timezone.utc),
        )
    )
    await maso_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-maso-turns",
            tab_id="tab-maso-turns",
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="maso-turn-today",
            payload={"status": "completed"},
            created_at=datetime(2026, 11, 29, 6, 0, tzinfo=timezone.utc),
        )
    )

    # 2. Cursor ACP session has 1 unmetered completed turn on 2026-11-29
    cur_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-cursor-acp")
    await cur_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-cursor-acp",
            tab_id="tab-cursor-acp",
            agent_type=AgentType.CURSOR,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="cursor-turn-today",
            payload={"status": "completed"},
            created_at=datetime(2026, 11, 29, 7, 0, tzinfo=timezone.utc),
        )
    )

    # 3. Retired reviewer session has 1 metered turn on 2026-11-29
    rev_store = AgentStreamStore(ws_id, "retired-reviewer-1")
    await rev_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="retired-reviewer-1",
            tab_id="retired-reviewer-1",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="review:task-with-retired-rev:1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 30000,
                    "cached": 28000,
                    "output": 1000,
                    "total": 3000,
                    "source": "claude",
                    "model": "claude-sonnet-4-6",
                },
            },
            created_at=datetime(2026, 11, 29, 1, 30, tzinfo=timezone.utc),
        )
    )

    res = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")

    # MASO 92,000 gross (12,000 eff) is split evenly across the 2 unmetered turns:
    # 46,000 gross (6,000 eff) on 2026-11-28 and 46,000 gross (6,000 eff) on 2026-11-29!
    # Cursor has 20,000 gross on 2026-11-29.
    # Retired Claude reviewer has 31,000 gross (3,000 eff) on 2026-11-29.
    assert res.windows["today"].totals.gross_total == 46000 + 20000 + 31000
    assert res.windows["7d"].totals.gross_total == 92000 + 20000 + 31000
    assert res.windows["7d"].unmetered_turns == 0

    # Verify retired reviewer is attributed to `task-with-retired-rev`
    task_row = next(t for t in res.windows["7d"].by_task if t.task_id == "task-with-retired-rev")
    assert task_row.reviewer_usage.gross_total == 31000
    assert task_row.reviewer_usage.total == 3000

    # Verify providers are sorted by gross_total descending (maso 92k > claude 31k > cursor 20k)
    provs_7d = [p.provider for p in res.windows["7d"].by_provider]
    assert provs_7d == ["maso", "claude", "cursor"]


@pytest.mark.asyncio
async def test_claude_jsonl_deduplicates_message_ids_and_preserves_cross_day_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for P1 review findings:
    1. Claude JSONL assistant messages with duplicate `message.id` (main and subagent)
       must be deduplicated so usage is not double-counted.
    2. Multi-turn Claude sessions spanning multiple days (e.g. 2026-11-28 and 2026-11-29)
       must preserve each turn's date and usage rather than collapsing all turns onto the
       last turn.
    3. Cursor `store.db` with multiple turns conserves the exact measured `used_tokens`
       without fabricating synthetic output/cached ratios or inflating `gross_total`.
    """
    import importlib
    import sqlite3

    runtime_home = tmp_path / "runtime_claude_crossday"
    state_root = runtime_home / "workspaces"
    fake_home = tmp_path / "fake_home_crossday"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    fake_home.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)
    enr_mod = importlib.import_module("claude_hub.services.token_usage_enrichment")
    monkeypatch.setattr(enr_mod, "_CURSOR_STORE_INDEX_CACHE", (0.0, {}))
    monkeypatch.setattr(enr_mod, "_CURSOR_SESSION_USAGE_CACHE", {})
    monkeypatch.setattr(enr_mod, "_CLAUDE_JSONL_INDEX_CACHE", (0.0, {}, {}))
    monkeypatch.setattr(enr_mod, "_CLAUDE_FILE_MESSAGES_CACHE", {})
    monkeypatch.setattr(enr_mod, "_CLAUDE_SESSION_TURNS_CACHE", {})
    monkeypatch.setattr("claude_hub.services.token_usage.local_maso_candidates", lambda: [])

    # 1. Create a 2-turn Cursor session with `used_tokens = 20000` on a single root checkpoint:
    # verify the 2 turns sum to exactly 20,000 (10,000 + 10,000) with 0 fabricated cached/output.
    cursor_asid = "cursor-2turn-sess"
    cursor_db_dir = fake_home / ".cursor" / "acp-sessions" / cursor_asid
    cursor_db_dir.mkdir(parents=True)
    conn = sqlite3.connect(str(cursor_db_dir / "store.db"))
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
    root_id = "cc" * 32
    meta_json = (
        json.dumps({"agentId": cursor_asid, "latestRootBlobId": root_id}).encode("utf-8").hex()
    )
    conn.execute("INSERT INTO meta VALUES ('0', ?)", (meta_json,))
    root_blob = b"\x2a\x04\x08\xa0\x9c\x01\x42\x20" + bytes.fromhex("dd" * 32)
    conn.execute("INSERT INTO blobs VALUES (?, ?)", (root_id, root_blob))
    conn.commit()
    conn.close()

    # 2. Create a Claude JSONL transcript with 2 turns across 2026-11-28 (1,100 gross) and
    # 2026-11-29 (9,100 gross), including duplicate assistant `message.id` rows in both main
    # and subagent threads.
    claude_asid = "claude-crossday-sid"
    proj_dir = fake_home / ".claude" / "projects" / "test-proj"
    proj_dir.mkdir(parents=True)
    jsonl_lines = [
        # Turn 1 on 2026-11-28: 1,000 input + 100 output = 1,100 gross (emitted twice with same id "msg-1")
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-11-28T05:00:00Z",
                "message": {"role": "user", "content": "Hello day 1"},
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-28T05:00:05Z",
                "message": {
                    "id": "msg-1",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 1000, "output_tokens": 100},
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-28T05:00:06Z",
                "message": {
                    "id": "msg-1",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 1000, "output_tokens": 100},
                },
            }
        ),
        json.dumps(
            {
                "type": "result",
                "timestamp": "2026-11-28T05:00:07Z",
                "subtype": "success",
            }
        ),
        # Turn 2 on 2026-11-29: main has 8,000 input (7,000 cached) + 500 output = 8,500 gross (duplicated id "msg-2"),
        # plus subagent thread "sub-tool-1" has 500 input + 100 output = 600 gross (duplicated id "sub-msg-1") -> 9,100 gross total!
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-11-29T06:00:00Z",
                "message": {"role": "user", "content": "Hello day 2"},
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-29T06:00:05Z",
                "message": {
                    "id": "msg-2",
                    "model": "claude-opus-5-5",
                    "usage": {
                        "input_tokens": 1000,
                        "cache_read_input_tokens": 7000,
                        "output_tokens": 500,
                    },
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-29T06:00:06Z",
                "message": {
                    "id": "msg-2",
                    "model": "claude-opus-5-5",
                    "usage": {
                        "input_tokens": 1000,
                        "cache_read_input_tokens": 7000,
                        "output_tokens": 500,
                    },
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "parent_tool_use_id": "sub-tool-1",
                "timestamp": "2026-11-29T06:00:08Z",
                "message": {
                    "id": "sub-msg-1",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 500, "output_tokens": 100},
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "parent_tool_use_id": "sub-tool-1",
                "timestamp": "2026-11-29T06:00:09Z",
                "message": {
                    "id": "sub-msg-1",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 500, "output_tokens": 100},
                },
            }
        ),
        json.dumps(
            {
                "type": "result",
                "timestamp": "2026-11-29T06:00:10Z",
                "subtype": "success",
            }
        ),
    ]
    (proj_dir / f"{claude_asid}.jsonl").write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")

    write_document(runtime_home / "workspaces" / "index.json", {"workspaces": []})
    write_document(runtime_home / "subagents.json", {"subagents": {}})
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-claude-crossday",
                    "name": "Claude Crossday Chat",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "agent_session_id": claude_asid,
                    "created_at": "2026-11-28T05:00:00Z",
                },
                {
                    "id": "tab-cursor-2turn",
                    "name": "Cursor 2-Turn Chat",
                    "agent_type": "cursor",
                    "session_kind": "chat",
                    "agent_session_id": cursor_asid,
                    "created_at": "2026-11-28T05:00:00Z",
                },
            ]
        },
    )

    # Stream for Claude has 2 unmetered completed turns: 2026-11-28 and 2026-11-29
    c_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-claude-crossday")
    await c_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-claude-crossday",
            tab_id="tab-claude-crossday",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="c-turn-1",
            payload={"status": "completed"},
            created_at=datetime(2026, 11, 28, 5, 0, 7, tzinfo=timezone.utc),
        )
    )
    await c_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-claude-crossday",
            tab_id="tab-claude-crossday",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="c-turn-2",
            payload={"status": "completed"},
            created_at=datetime(2026, 11, 29, 6, 0, 10, tzinfo=timezone.utc),
        )
    )

    # Stream for Cursor has 2 unmetered completed turns: 2026-11-28 and 2026-11-29
    cur_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-cursor-2turn")
    await cur_store.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-cursor-2turn",
            tab_id="tab-cursor-2turn",
            agent_type=AgentType.CURSOR,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="cur-turn-1",
            payload={"status": "completed"},
            created_at=datetime(2026, 11, 28, 5, 0, tzinfo=timezone.utc),
        )
    )
    await cur_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-cursor-2turn",
            tab_id="tab-cursor-2turn",
            agent_type=AgentType.CURSOR,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="cur-turn-2",
            payload={"status": "completed"},
            created_at=datetime(2026, 11, 29, 6, 0, tzinfo=timezone.utc),
        )
    )

    res = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")

    # Verify Claude deduplicated total is 1,100 (day 1) + 9,100 (day 2) = 10,200 (NOT 19,300),
    # and Cursor 2-turn total is conserved at 20,000 (10,000 day 1 + 10,000 day 2, NOT 30,000)
    claude_prov_7d = next(p for p in res.windows["7d"].by_provider if p.provider == "claude")
    cursor_prov_7d = next(p for p in res.windows["7d"].by_provider if p.provider == "cursor")
    assert claude_prov_7d.usage.gross_total == 10200
    assert claude_prov_7d.turns == 2
    assert cursor_prov_7d.usage.gross_total == 20000
    assert cursor_prov_7d.usage.cached == 0
    assert cursor_prov_7d.usage.output == 0

    # Verify Today (2026-11-29) only includes day 2 usage: 9,100 (Claude) + 10,000 (Cursor) = 19,100
    assert res.windows["today"].totals.gross_total == 9100 + 10000
    day1_pt = next(pt for pt in res.windows["7d"].daily_series if pt.date == "2026-11-28")
    day2_pt = next(pt for pt in res.windows["7d"].daily_series if pt.date == "2026-11-29")
    assert day1_pt.usage.gross_total == 1100 + 10000
    assert day2_pt.usage.gross_total == 9100 + 10000


@pytest.mark.asyncio
async def test_maso_rotation_segment_reconciliation_cursor_mixed_metering_and_claude_subagent_dates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for P1 review findings in review cycle 2:
    1. MASO rotation reconciliation: when an old rotated MASO segment (1,000 gross on 2026-11-28)
       is already metered on the Hub turn and the new active MASO segment (500 gross on 2026-11-29)
       is unmetered on the Hub turn, each segment reconciles against its own turns so 2026-11-28
       stays 1,000 and 2026-11-29 gets 500 (NOT 2,000 on 11-28 and 0 on 11-29).
    2. Cursor mixed metered/unmetered conservation: when `store.db` has `used_tokens = 20000`
       and turn 1 already has 5,000 metered tokens, turn 2 receives only the remaining 15,000
       so the session total is conserved at 20,000 (NOT 25,000).
    3. Standalone Claude `subagents/*.jsonl` file with a timestamp on 2026-11-28 (9,000 gross)
       attaches to the 2026-11-28 turn rather than migrating to 2026-11-29.
    """
    import importlib
    import sqlite3

    import httpx

    runtime_home = tmp_path / "runtime_cycle2"
    state_root = runtime_home / "workspaces"
    fake_home = tmp_path / "fake_home_cycle2"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    fake_home.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)
    enr_mod = importlib.import_module("claude_hub.services.token_usage_enrichment")
    monkeypatch.setattr(enr_mod, "_CURSOR_STORE_INDEX_CACHE", (0.0, {}))
    monkeypatch.setattr(enr_mod, "_CURSOR_SESSION_USAGE_CACHE", {})
    monkeypatch.setattr(enr_mod, "_CLAUDE_JSONL_INDEX_CACHE", (0.0, {}, {}))
    monkeypatch.setattr(enr_mod, "_CLAUDE_FILE_MESSAGES_CACHE", {})
    monkeypatch.setattr(enr_mod, "_CLAUDE_SESSION_TURNS_CACHE", {})
    monkeypatch.setattr(enr_mod, "_MASO_INDEX_HEADER_CACHE", {})
    monkeypatch.setattr(
        "claude_hub.services.token_usage.local_maso_candidates",
        lambda: ["http://127.0.0.1:18997"],
    )

    # 1. Create rotated MASO session `maso-old-seg` (2026-11-28T05:00:00Z = 1795842000.0)
    # and active MASO session `maso-new-seg` (2026-11-29T06:00:00Z = 1795932000.0)
    # both linked to `CLAUDE_HUB_TAB_ID=11111111-2222-3333-4444-555555555555`
    tab_uuid = "11111111-2222-3333-4444-555555555555"
    old_maso_dir = fake_home / ".maso" / "sessions" / "maso-old-seg"
    new_maso_dir = fake_home / ".maso" / "sessions" / "maso-new-seg"
    old_maso_dir.mkdir(parents=True)
    new_maso_dir.mkdir(parents=True)
    (old_maso_dir / "index.json").write_text(
        json.dumps(
            {
                "updated_at": 1795842000.0,
                "prompt": f"export CLAUDE_HUB_TAB_ID={tab_uuid}",
                "model": "maso:model-alpha",
            }
        ),
        encoding="utf-8",
    )
    (new_maso_dir / "index.json").write_text(
        json.dumps(
            {
                "updated_at": 1795932000.0,
                "prompt": f"export CLAUDE_HUB_TAB_ID={tab_uuid}",
                "model": "maso:model-alpha",
            }
        ),
        encoding="utf-8",
    )

    class _FakeMasoRotClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "_FakeMasoRotClient":
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def get(self, url: str) -> httpx.Response:
            if url.endswith("/api/token-usage"):
                return httpx.Response(
                    200,
                    json={
                        "by_session": {
                            "maso-old-seg": {
                                "prompt_tokens": 900,
                                "cached_tokens": 0,
                                "completion_tokens": 100,
                                "total_tokens": 1000,
                            },
                            "maso-new-seg": {
                                "prompt_tokens": 400,
                                "cached_tokens": 0,
                                "completion_tokens": 100,
                                "total_tokens": 500,
                            },
                        }
                    },
                )
            if url.endswith("/api/sessions"):
                return httpx.Response(
                    200,
                    json={
                        "sessions": [
                            {
                                "session_id": "maso-old-seg",
                                "model": "maso:model-alpha",
                                "updated_at": 1795842000.0,
                            },
                            {
                                "session_id": "maso-new-seg",
                                "model": "maso:model-alpha",
                                "updated_at": 1795932000.0,
                            },
                        ]
                    },
                )
            return httpx.Response(404)

    monkeypatch.setattr("claude_hub.services.token_usage.httpx.AsyncClient", _FakeMasoRotClient)

    # 2. Cursor session with `used_tokens = 20000`, where turn 1 is metered (5,000) and turn 2 is unmetered
    cursor_asid = "cursor-mixed-sess"
    cursor_db_dir = fake_home / ".cursor" / "acp-sessions" / cursor_asid
    cursor_db_dir.mkdir(parents=True)
    conn = sqlite3.connect(str(cursor_db_dir / "store.db"))
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
    root_id = "ee" * 32
    meta_json = (
        json.dumps({"agentId": cursor_asid, "latestRootBlobId": root_id}).encode("utf-8").hex()
    )
    conn.execute("INSERT INTO meta VALUES ('0', ?)", (meta_json,))
    root_blob = b"\x2a\x04\x08\xa0\x9c\x01\x42\x20" + bytes.fromhex("ff" * 32)
    conn.execute("INSERT INTO blobs VALUES (?, ?)", (root_id, root_blob))
    conn.commit()
    conn.close()

    # 3. Claude session with 2 main turns (2026-11-28: 1,000 gross; 2026-11-29: 2,000 gross)
    # and a standalone `subagents/agent-sub1.jsonl` file on 2026-11-28 with 9,000 gross
    claude_asid = "claude-subfile-sid"
    proj_dir = fake_home / ".claude" / "projects" / "test-proj-2"
    sub_dir = proj_dir / claude_asid / "subagents"
    sub_dir.mkdir(parents=True)
    main_lines = [
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-11-28T05:00:00Z",
                "message": {"role": "user", "content": "Day 1"},
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-28T05:00:05Z",
                "message": {
                    "id": "m-d1",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 900, "output_tokens": 100},
                },
            }
        ),
        json.dumps(
            {
                "type": "result",
                "timestamp": "2026-11-28T05:00:10Z",
                "subtype": "success",
            }
        ),
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-11-29T06:00:00Z",
                "message": {"role": "user", "content": "Day 2"},
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-29T06:00:05Z",
                "message": {
                    "id": "m-d2",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 1800, "output_tokens": 200},
                },
            }
        ),
        json.dumps(
            {
                "type": "result",
                "timestamp": "2026-11-29T06:00:10Z",
                "subtype": "success",
            }
        ),
    ]
    (proj_dir / f"{claude_asid}.jsonl").write_text("\n".join(main_lines) + "\n", encoding="utf-8")
    (sub_dir / "agent-sub1.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-28T05:00:08Z",
                "message": {
                    "id": "subfile-m1",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 8000, "output_tokens": 1000},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    write_document(runtime_home / "workspaces" / "index.json", {"workspaces": []})
    write_document(runtime_home / "subagents.json", {"subagents": {}})
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": tab_uuid,
                    "name": "MASO Rotated Chat",
                    "agent_type": "maso",
                    "session_kind": "chat",
                    "agent_session_id": "maso-new-seg",
                    "created_at": "2026-11-28T04:00:00Z",
                },
                {
                    "id": "tab-cursor-mixed",
                    "name": "Cursor Mixed Chat",
                    "agent_type": "cursor",
                    "session_kind": "chat",
                    "agent_session_id": cursor_asid,
                    "created_at": "2026-11-28T04:00:00Z",
                },
                {
                    "id": "tab-claude-subfile",
                    "name": "Claude Subfile Chat",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "agent_session_id": claude_asid,
                    "created_at": "2026-11-28T04:00:00Z",
                },
            ]
        },
    )

    # MASO stream: turn 1 (2026-11-28) is ALREADY metered (1,000 gross); turn 2 (2026-11-29) is unmetered
    maso_st = AgentStreamStore("terminal-tabs", f"terminal-tab-{tab_uuid}")
    await maso_st.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id=f"terminal-tab-{tab_uuid}",
            tab_id=tab_uuid,
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="m-rot-t1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 900,
                    "cached": 0,
                    "output": 100,
                    "total": 1000,
                    "source": "maso",
                    "model": "maso:model-alpha",
                },
            },
            created_at=datetime(2026, 11, 28, 4, 59, 0, tzinfo=timezone.utc),
        )
    )
    await maso_st.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id=f"terminal-tab-{tab_uuid}",
            tab_id=tab_uuid,
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="m-rot-t2",
            payload={"status": "completed"},
            created_at=datetime(2026, 11, 29, 5, 59, 0, tzinfo=timezone.utc),
        )
    )

    # Cursor stream: turn 1 (2026-11-28) is metered (5,000 gross); turn 2 (2026-11-29) is unmetered
    cur_st = AgentStreamStore("terminal-tabs", "terminal-tab-tab-cursor-mixed")
    await cur_st.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-cursor-mixed",
            tab_id="tab-cursor-mixed",
            agent_type=AgentType.CURSOR,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="cm-t1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 5000,
                    "cached": 0,
                    "output": 0,
                    "total": 5000,
                    "source": "cursor",
                },
            },
            created_at=datetime(2026, 11, 28, 5, 0, 0, tzinfo=timezone.utc),
        )
    )
    await cur_st.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-cursor-mixed",
            tab_id="tab-cursor-mixed",
            agent_type=AgentType.CURSOR,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="cm-t2",
            payload={"status": "completed"},
            created_at=datetime(2026, 11, 29, 6, 0, 0, tzinfo=timezone.utc),
        )
    )

    res = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")

    # 1. MASO total in 7d is 1,000 (day 1) + 500 (day 2) = 1,500
    maso_p = next(p for p in res.windows["7d"].by_provider if p.provider == "maso")
    assert maso_p.usage.gross_total == 1500

    # 2. Cursor total in 7d is conserved at 20,000 (5,000 day 1 + 15,000 day 2)
    cur_p = next(p for p in res.windows["7d"].by_provider if p.provider == "cursor")
    assert cur_p.usage.gross_total == 20000

    # 3. Claude total in 7d is 10,000 on day 1 (1,000 main + 9,000 standalone subagent) + 2,000 on day 2 = 12,000
    claude_p = next(p for p in res.windows["7d"].by_provider if p.provider == "claude")
    assert claude_p.usage.gross_total == 12000

    # Verify per-day buckets:
    # 2026-11-28: MASO 1,000 + Cursor 5,000 + Claude 10,000 = 16,000
    # 2026-11-29 (Today): MASO 500 + Cursor 15,000 + Claude 2,000 = 17,500
    d1 = next(pt for pt in res.windows["7d"].daily_series if pt.date == "2026-11-28")
    d2 = next(pt for pt in res.windows["7d"].daily_series if pt.date == "2026-11-29")
    assert d1.usage.gross_total == 16000
    assert d2.usage.gross_total == 17500
    assert res.windows["today"].totals.gross_total == 17500


@pytest.mark.asyncio
async def test_claude_progressive_message_updates_and_identity_anchored_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify canonical Claude JSONL message merger and identity/timestamp-anchored turn reconciliation:
    1. When a main or standalone subagent JSONL emits a `usage=0` placeholder or partial
       `output_tokens=101` followed by a final record for the same `message.id` with
       `output_tokens=150`, the canonical merger takes the latest/final valid usage (not
       the first seen record or 0).
    2. When a standalone `subagents/*.jsonl` file spans multiple days (e.g. 2026-11-28 and
       2026-11-29), each day's messages are attributed to the turn on that date rather than
       flattening the whole subagent file onto `last_ts`.
    3. When a Hub session has 2 turns — Turn 1 on 2026-11-28 ALREADY metered (1,000 gross)
       and Turn 2 on 2026-11-29 unmetered (e.g. a failed/empty turn with no new JSONL entry) —
       and the JSONL file has only 1 turn (Turn 1 on 2026-11-28 = 1,000 gross), Turn 1's
       JSONL entry is matched to the already-metered Turn 1 and excluded, so Turn 2 on
       2026-11-29 stays at 0 (never copying yesterday's 1,000 onto today's turn).
    """
    import importlib

    runtime_home = tmp_path / "runtime_canonical"
    state_root = runtime_home / "workspaces"
    fake_home = tmp_path / "fake_home_canonical"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    fake_home.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)
    enr_mod = importlib.import_module("claude_hub.services.token_usage_enrichment")
    monkeypatch.setattr(enr_mod, "_CLAUDE_JSONL_INDEX_CACHE", (0.0, {}, {}))
    monkeypatch.setattr(enr_mod, "_CLAUDE_FILE_MESSAGES_CACHE", {})
    monkeypatch.setattr(enr_mod, "_CLAUDE_SESSION_TURNS_CACHE", {})
    monkeypatch.setattr("claude_hub.services.token_usage.local_maso_candidates", lambda: [])

    # Session A (`claude-prog-sid`):
    # - Main JSONL has 1 turn on 2026-11-28 where `msg-prog` first appears with 0 usage,
    #   then with output_tokens=101 (input=1000), then final output_tokens=150 (input=1000) -> 1,150 gross.
    # - Standalone subagent `subagents/agent-multiday.jsonl` has:
    #   - `sub-m1` on 2026-11-28: first 0 usage, then 2,000 input + 300 output = 2,300 gross.
    #   - `sub-m2` on 2026-11-29: first 4,000 input + 100 output, then final 4,000 input + 400 output = 4,400 gross.
    # - Hub stream for Session A has:
    #   - Turn 1 on 2026-11-28 ALREADY metered with 1,150 main usage
    #   - Turn 2 on 2026-11-29 unmetered completed (0 main JSONL usage on 11-29, only the 11-29 subagent 4,400!)
    claude_asid = "claude-prog-sid"
    proj_dir = fake_home / ".claude" / "projects" / "test-proj-canonical"
    sub_dir = proj_dir / claude_asid / "subagents"
    sub_dir.mkdir(parents=True)
    main_lines = [
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-11-28T05:00:00Z",
                "message": {"role": "user", "content": "Run task"},
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-28T05:00:01Z",
                "message": {
                    "id": "msg-prog",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-28T05:00:02Z",
                "message": {
                    "id": "msg-prog",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 1000, "output_tokens": 101},
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-28T05:00:03Z",
                "message": {
                    "id": "msg-prog",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 1000, "output_tokens": 150},
                },
            }
        ),
        json.dumps(
            {
                "type": "result",
                "timestamp": "2026-11-28T05:00:04Z",
                "subtype": "success",
            }
        ),
    ]
    (proj_dir / f"{claude_asid}.jsonl").write_text("\n".join(main_lines) + "\n", encoding="utf-8")

    sub_lines = [
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-28T05:00:02Z",
                "message": {
                    "id": "sub-m1",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-28T05:00:03Z",
                "message": {
                    "id": "sub-m1",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 2000, "output_tokens": 300},
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-29T06:00:02Z",
                "message": {
                    "id": "sub-m2",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 4000, "output_tokens": 100},
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-29T06:00:04Z",
                "message": {
                    "id": "sub-m2",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 4000, "output_tokens": 400},
                },
            }
        ),
    ]
    (sub_dir / "agent-multiday.jsonl").write_text("\n".join(sub_lines) + "\n", encoding="utf-8")

    write_document(runtime_home / "workspaces" / "index.json", {"workspaces": []})
    write_document(runtime_home / "subagents.json", {"subagents": {}})
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-claude-prog",
                    "name": "Claude Progressive Chat",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "agent_session_id": claude_asid,
                    "created_at": "2026-11-28T05:00:00Z",
                }
            ]
        },
    )

    c_st = AgentStreamStore("terminal-tabs", "terminal-tab-tab-claude-prog")
    # Turn 1 on 2026-11-28 is ALREADY metered with 1,150 main usage
    await c_st.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-claude-prog",
            tab_id="tab-claude-prog",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="cp-t1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 1000,
                    "cached": 0,
                    "output": 150,
                    "total": 1150,
                    "source": "claude",
                    "model": "claude-opus-5-5",
                },
            },
            created_at=datetime(2026, 11, 28, 5, 0, 4, tzinfo=timezone.utc),
        )
    )
    # Turn 2 on 2026-11-29 is unmetered completed (no new main JSONL turn on 11-29!)
    await c_st.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-claude-prog",
            tab_id="tab-claude-prog",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="cp-t2",
            payload={"status": "completed"},
            created_at=datetime(2026, 11, 29, 6, 0, 5, tzinfo=timezone.utc),
        )
    )

    res = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")

    # Day 1 (2026-11-28): 1,150 main + 2,300 subagent (day 1 part) = 3,450 gross
    # Day 2 (2026-11-29): 0 main (NOT 1,150 copied from day 1!) + 4,400 subagent (day 2 part) = 4,400 gross
    # Total 7d = 3,450 + 4,400 = 7,850 gross
    d1 = next(pt for pt in res.windows["7d"].daily_series if pt.date == "2026-11-28")
    d2 = next(pt for pt in res.windows["7d"].daily_series if pt.date == "2026-11-29")
    assert d1.usage.gross_total == 3450
    assert d2.usage.gross_total == 4400
    assert res.windows["today"].totals.gross_total == 4400
    assert res.windows["7d"].totals.gross_total == 7850


@pytest.mark.asyncio
async def test_claude_local_tz_subagent_bucketing_metered_parent_and_unmatched_jsonl_dates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for all 4 P1 defects in Review Cycle 4:
    1. Standalone subagent JSONL with `2026-11-28T15:00:00Z` (9,000 gross -> 23:00 Asia/Shanghai
       on 2026-11-28) and `2026-11-28T17:00:00Z` (1,000 gross -> 01:00 Asia/Shanghai on 2026-11-29)
       must bucket by local date in `target_tz` (`Asia/Shanghai`), putting 9,000 on 2026-11-28 and
       1,000 on 2026-11-29 (NOT merging both under UTC `2026-11-28` with `last_ts=17:00Z`).
    2. When a Hub session has 1 unmetered turn on 2026-11-29 (`06:00Z`), and its JSONL file has
       1 turn on 2026-11-28 (`05:00Z`, 5,000 gross), the 2026-11-28 JSONL turn must NOT be paired
       onto the 2026-11-29 Hub turn just because `len(c_turns) == len(unmetered) == 1`; instead
       the 5,000 gross stays on 2026-11-28.
    3. When a Hub session's sole turn on 2026-11-29 is ALREADY marked metered (`main=1,000, child=0`),
       standalone `subagents/agent-1.jsonl` (`9,000` gross on 2026-11-29) must still be attached so
       the session total becomes `10,000` gross.
    """
    import importlib

    runtime_home = tmp_path / "runtime_cycle4"
    state_root = runtime_home / "workspaces"
    fake_home = tmp_path / "fake_home_cycle4"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    fake_home.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)
    enr_mod = importlib.import_module("claude_hub.services.token_usage_enrichment")
    monkeypatch.setattr(enr_mod, "_CLAUDE_JSONL_INDEX_CACHE", (0.0, {}, {}))
    monkeypatch.setattr(enr_mod, "_CLAUDE_FILE_MESSAGES_CACHE", {})
    monkeypatch.setattr(enr_mod, "_CLAUDE_SESSION_TURNS_CACHE", {})
    monkeypatch.setattr("claude_hub.services.token_usage.local_maso_candidates", lambda: [])

    proj_dir = fake_home / ".claude" / "projects" / "test-proj-c4"
    proj_dir.mkdir(parents=True)

    # Case 1: `sid-tz-sub` has a standalone subagent with 15:00Z (11-28 23:00 CST = 9,000)
    # and 17:00Z (11-29 01:00 CST = 1,000)
    sub_tz_dir = proj_dir / "sid-tz-sub" / "subagents"
    sub_tz_dir.mkdir(parents=True)
    (sub_tz_dir / "agent-tz.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-28T15:00:00Z",
                        "message": {
                            "id": "tz-m1",
                            "model": "claude-opus-5-5",
                            "usage": {"input_tokens": 8000, "output_tokens": 1000},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-28T17:00:00Z",
                        "message": {
                            "id": "tz-m2",
                            "model": "claude-opus-5-5",
                            "usage": {"input_tokens": 900, "output_tokens": 100},
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Case 2: `sid-date-mismatch` has 1 JSONL turn on 2026-11-28 (5,000 gross),
    # while its Hub stream has 1 unmetered completed turn on 2026-11-29
    (proj_dir / "sid-date-mismatch.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": "2026-11-28T05:00:00Z",
                        "message": {"role": "user", "content": "Day 1 prompt"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-28T05:00:05Z",
                        "message": {
                            "id": "dm-m1",
                            "model": "claude-opus-5-5",
                            "usage": {"input_tokens": 4500, "output_tokens": 500},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "timestamp": "2026-11-28T05:00:06Z",
                        "subtype": "success",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Case 3: `sid-metered-parent` has 1 metered Hub turn on 2026-11-29 (main=1,000, child=0)
    # and a standalone `subagents/agent-1.jsonl` on 2026-11-29 with 9,000 gross
    sub_mp_dir = proj_dir / "sid-metered-parent" / "subagents"
    sub_mp_dir.mkdir(parents=True)
    (sub_mp_dir / "agent-1.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-29T06:00:05Z",
                "message": {
                    "id": "mp-sub-1",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 8000, "output_tokens": 1000},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    write_document(runtime_home / "workspaces" / "index.json", {"workspaces": []})
    write_document(runtime_home / "subagents.json", {"subagents": {}})
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-tz-sub",
                    "name": "TZ Subagent Chat",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "agent_session_id": "sid-tz-sub",
                    "created_at": "2026-11-28T14:00:00Z",
                },
                {
                    "id": "tab-date-mismatch",
                    "name": "Date Mismatch Chat",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "agent_session_id": "sid-date-mismatch",
                    "created_at": "2026-11-28T05:00:00Z",
                },
                {
                    "id": "tab-metered-parent",
                    "name": "Metered Parent Chat",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "agent_session_id": "sid-metered-parent",
                    "created_at": "2026-11-29T06:00:00Z",
                },
            ]
        },
    )

    # Stream for Case 2: 1 unmetered turn on 2026-11-29
    dm_st = AgentStreamStore("terminal-tabs", "terminal-tab-tab-date-mismatch")
    await dm_st.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-date-mismatch",
            tab_id="tab-date-mismatch",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="dm-turn-today",
            payload={"status": "completed"},
            created_at=datetime(2026, 11, 29, 6, 0, 0, tzinfo=timezone.utc),
        )
    )

    # Stream for Case 3: 1 ALREADY metered turn on 2026-11-29 (main=1,000, child=0)
    mp_st = AgentStreamStore("terminal-tabs", "terminal-tab-tab-metered-parent")
    await mp_st.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-metered-parent",
            tab_id="tab-metered-parent",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="mp-turn-today",
            payload={
                "status": "completed",
                "usage": {
                    "input": 900,
                    "cached": 0,
                    "output": 100,
                    "total": 1000,
                    "source": "claude",
                    "model": "claude-opus-5-5",
                },
            },
            created_at=datetime(2026, 11, 29, 6, 0, 0, tzinfo=timezone.utc),
        )
    )

    res = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")

    # Verify Case 3: `tab-metered-parent` has 1,000 main + 9,000 subagent = 10,000 gross on 2026-11-29
    mp_chat = next(c for c in res.windows["7d"].by_chat if c.chat_id == "tab-metered-parent")
    assert mp_chat.usage.gross_total == 10000
    assert mp_chat.main_usage.gross_total == 1000
    assert mp_chat.child_usage.gross_total == 9000

    # Verify daily buckets in Asia/Shanghai:
    # - 2026-11-28: 9,000 (from sid-tz-sub 15:00Z = 23:00 CST) + 5,000 (from sid-date-mismatch 11-28) = 14,000
    # - 2026-11-29 (Today): 1,000 (from sid-tz-sub 17:00Z = 01:00 CST) + 0 (from sid-date-mismatch 11-29) + 10,000 (from sid-metered-parent) = 11,000
    d1 = next(pt for pt in res.windows["7d"].daily_series if pt.date == "2026-11-28")
    d2 = next(pt for pt in res.windows["7d"].daily_series if pt.date == "2026-11-29")
    assert d1.usage.gross_total == 14000
    assert d2.usage.gross_total == 11000
    assert res.windows["today"].totals.gross_total == 11000
    assert res.windows["7d"].totals.gross_total == 25000


@pytest.mark.asyncio
async def test_claude_cross_midnight_turn_deduplication_and_live_cache_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify both Review Cycle 5 P1 fixes:
    1. A single Claude turn that starts before local midnight (`2026-11-28T15:59:00Z` =
       `23:59` Asia/Shanghai on 2026-11-28 in JSONL) and whose Hub `TURN_COMPLETED` event
       lands just after midnight (`2026-11-28T16:01:00Z` = `00:01` Asia/Shanghai on 2026-11-29)
       must deduplicate against the Hub turn (total = 1,000 across 7d/30d/all, NOT 2,000).
    2. Updating a local Claude JSONL file from 1,000 to 9,000 between two consecutive calls
       to `read_token_usage()` (WITHOUT manually clearing any caches) immediately invalidates
       the outer response cache and returns 9,000 on the second call.
    """
    import importlib

    runtime_home = tmp_path / "runtime_cycle5"
    state_root = runtime_home / "workspaces"
    fake_home = tmp_path / "fake_home_cycle5"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    fake_home.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)
    monkeypatch.setattr("claude_hub.services.token_usage.local_maso_candidates", lambda: [])

    proj_dir = fake_home / ".claude" / "projects" / "test-proj-c5"
    proj_dir.mkdir(parents=True)
    jf_path = proj_dir / "sid-midnight.jsonl"

    # Initial JSONL turn at 23:59 Asia/Shanghai (15:59Z) with 1,000 gross tokens
    jf_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": "2026-11-28T15:58:50Z",
                        "message": {"role": "user", "content": "Cross-midnight turn"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-28T15:59:00Z",
                        "message": {
                            "id": "mid-m1",
                            "model": "claude-opus-5-5",
                            "usage": {"input_tokens": 900, "output_tokens": 100},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "timestamp": "2026-11-28T15:59:30Z",
                        "subtype": "success",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    write_document(runtime_home / "workspaces" / "index.json", {"workspaces": []})
    write_document(runtime_home / "subagents.json", {"subagents": {}})
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-midnight",
                    "name": "Cross-Midnight Chat",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "agent_session_id": "sid-midnight",
                    "created_at": "2026-11-28T15:58:00Z",
                }
            ]
        },
    )

    # Hub TURN_COMPLETED lands just after local midnight at 00:01 Asia/Shanghai (16:01Z)
    mid_st = AgentStreamStore("terminal-tabs", "terminal-tab-tab-midnight")
    await mid_st.append(
        AgentStreamEvent(
            stream_sequence=0,
            session_id="terminal-tab-tab-midnight",
            tab_id="tab-midnight",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-midnight-1",
            payload={
                "status": "completed",
                "usage": {
                    "input": 900,
                    "cached": 0,
                    "output": 100,
                    "total": 1000,
                    "source": "claude",
                    "model": "claude-opus-5-5",
                },
            },
            created_at=datetime(2026, 11, 28, 16, 1, 0, tzinfo=timezone.utc),
        )
    )

    res1 = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")
    # Must NOT duplicate the cross-midnight turn into 2,000!
    assert res1.windows["7d"].totals.gross_total == 1000
    assert res1.windows["30d"].totals.gross_total == 1000
    assert res1.windows["all"].totals.gross_total == 1000

    # Now update the local JSONL file from 1,000 to 9,000 WITHOUT clearing any caches
    jf_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": "2026-11-28T15:58:50Z",
                        "message": {"role": "user", "content": "Cross-midnight turn"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-28T15:59:00Z",
                        "message": {
                            "id": "mid-m1",
                            "model": "claude-opus-5-5",
                            "usage": {"input_tokens": 8000, "output_tokens": 1000},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "timestamp": "2026-11-28T15:59:30Z",
                        "subtype": "success",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    res2 = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")
    assert res2.windows["7d"].totals.gross_total == 9000
    assert res2.windows["30d"].totals.gross_total == 9000
    assert res2.windows["all"].totals.gross_total == 9000

    # 3. Verify 2-turn causal & monotonic matching across midnight:
    # Turn 1: JSONL at 23:59:00 CST (15:59:00Z, 1,000 gross) / Hub TURN_COMPLETED at 00:01:00 CST (16:01:00Z, 1,000 gross)
    # Turn 2: JSONL at 00:01:30 CST (16:01:30Z, 9,000 gross) / Hub TURN_COMPLETED at 00:02:00 CST (16:02:00Z, 9,000 gross)
    # Turn 1 must NOT steal Turn 2's 00:01:30 JSONL (which is 30s in the future after Turn 1's 00:01:00 completion)!
    # Total must be 10,000 (1,000 + 9,000), NOT 18,000.
    jf_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": "2026-11-28T15:58:50Z",
                        "message": {"role": "user", "content": "Turn 1"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-28T15:59:00Z",
                        "message": {
                            "id": "mid-m1",
                            "model": "claude-opus-5-5",
                            "usage": {"input_tokens": 900, "output_tokens": 100},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "timestamp": "2026-11-28T15:59:30Z",
                        "subtype": "success",
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": "2026-11-28T16:01:15Z",
                        "message": {"role": "user", "content": "Turn 2"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-28T16:01:30Z",
                        "message": {
                            "id": "mid-m2",
                            "model": "claude-opus-5-5",
                            "usage": {"input_tokens": 8000, "output_tokens": 1000},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "timestamp": "2026-11-28T16:01:45Z",
                        "subtype": "success",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    await mid_st.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-midnight",
            tab_id="tab-midnight",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-midnight-2",
            payload={
                "status": "completed",
                "usage": {
                    "input": 8000,
                    "cached": 0,
                    "output": 1000,
                    "total": 9000,
                    "source": "claude",
                    "model": "claude-opus-5-5",
                },
            },
            created_at=datetime(2026, 11, 28, 16, 2, 0, tzinfo=timezone.utc),
        )
    )

    res3 = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")
    assert res3.windows["today"].totals.gross_total == 10000
    assert res3.windows["7d"].totals.gross_total == 10000
    assert res3.windows["30d"].totals.gross_total == 10000
    assert res3.windows["all"].totals.gross_total == 10000


@pytest.mark.asyncio
async def test_claude_adapter_and_standalone_subagent_jsonl_dedupe_and_progressive_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end regression test through `ClaudeJsonlAdapter -> AgentStreamStore -> read_token_usage()`:
    1. When `ClaudeJsonlAdapter` meters a child thread (`parent_tool_use_id="toolu_123"`,
       `message.id="sub-m1"`, 9,000 gross) alongside the main thread (`1,000` gross), AND
       standalone `subagents/agent-abc.jsonl` coexists on disk with the same subagent message
       (`message.id="sub-m1"`, 9,000 gross), `Today`, `7d`, `30d`, and `All` must all equal
       `10,000` (`1,000 + 9,000`, NOT `19,000`), and `Child Agents` must contain only ONE
       child entry (`thread:toolu_123`), never both `thread:toolu_123` and `thread:agent-abc`.
    2. When `subagents/agent-abc.jsonl` receives a progressive usage update on `sub-m1`
       (e.g. output_tokens increases so child usage grows from 9,000 to 12,000), the existing
       `toolu_123` child thread is upgraded in-place to 12,000 (`1,000 + 12,000 = 13,000`
       across `Today`/`7d`/`30d`/`All`) without doubling to `22,000`.
    """
    import importlib

    runtime_home = tmp_path / "runtime_cycle7"
    state_root = runtime_home / "workspaces"
    fake_home = tmp_path / "fake_home_cycle7"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    fake_home.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)
    monkeypatch.setattr("claude_hub.services.token_usage.local_maso_candidates", lambda: [])

    claude_asid = "sid-sub-dedupe"
    proj_dir = fake_home / ".claude" / "projects" / "test-proj-c7"
    sub_dir = proj_dir / claude_asid / "subagents"
    sub_dir.mkdir(parents=True)

    write_document(runtime_home / "workspaces" / "index.json", {"workspaces": []})
    write_document(runtime_home / "subagents.json", {"subagents": {}})
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-sub-dedupe",
                    "name": "Claude Subagent Dedupe Chat",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "agent_session_id": claude_asid,
                    "created_at": "2026-11-29T06:00:00Z",
                }
            ]
        },
    )

    # 1. Normalize live records via ClaudeJsonlAdapter and persist to AgentStreamStore
    adapter = ClaudeJsonlAdapter()
    ctx = NormalizeContext(
        session_id="terminal-tab-tab-sub-dedupe",
        tab_id="tab-sub-dedupe",
        agent_type=AgentType.CLAUDE,
        run_epoch=1,
        turn_id="turn-sub-1",
    )
    events = []
    events.extend(
        adapter.normalize_line(
            {
                "type": "assistant",
                "timestamp": "2026-11-29T06:00:01Z",
                "message": {
                    "id": "main-m1",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 900, "output_tokens": 100},
                    "content": [{"type": "text", "text": "Running subagent"}],
                },
            },
            ctx,
        )
    )
    events.extend(
        adapter.normalize_line(
            {
                "type": "assistant",
                "timestamp": "2026-11-29T06:00:02Z",
                "parent_tool_use_id": "toolu_123",
                "message": {
                    "id": "sub-m1",
                    "model": "claude-haiku-4-5",
                    "usage": {"input_tokens": 8000, "output_tokens": 1000},
                    "content": [{"type": "text", "text": "Subagent output"}],
                },
            },
            ctx,
        )
    )
    events.extend(
        adapter.normalize_line(
            {
                "type": "result",
                "timestamp": "2026-11-29T06:00:05Z",
                "subtype": "success",
                "is_error": False,
                "result": "Done",
            },
            ctx,
        )
    )

    store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-sub-dedupe")
    for ev in events:
        ev.created_at = datetime(2026, 11, 29, 6, 0, 5, tzinfo=timezone.utc)
        await store.append(ev)

    # 2. Write standalone `subagents/agent-abc.jsonl` on disk with the same subagent message
    sub_jf = sub_dir / "agent-abc.jsonl"
    sub_jf.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-29T06:00:02Z",
                "isSidechain": True,
                "agentId": "abc",
                "message": {
                    "id": "sub-m1",
                    "model": "claude-haiku-4-5",
                    "usage": {"input_tokens": 8000, "output_tokens": 1000},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    res1 = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")
    for w_key in ("today", "7d", "30d", "all"):
        w = res1.windows[w_key]
        assert (
            w.totals.gross_total == 10000
        ), f"window {w_key} expected 10000, got {w.totals.gross_total}"
        assert w.main_totals.gross_total == 1000
        assert w.child_totals.gross_total == 9000
        assert len(w.child_agents) == 1
        assert "toolu_123" in w.child_agents[0].id
        assert "agent-abc" not in w.child_agents[0].id

    # 3. Now append a progressive usage update to `subagents/agent-abc.jsonl` (9,000 -> 12,000)
    sub_jf.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-29T06:00:02Z",
                        "isSidechain": True,
                        "agentId": "abc",
                        "message": {
                            "id": "sub-m1",
                            "model": "claude-haiku-4-5",
                            "usage": {"input_tokens": 8000, "output_tokens": 1000},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-29T06:00:04Z",
                        "isSidechain": True,
                        "agentId": "abc",
                        "message": {
                            "id": "sub-m1",
                            "model": "claude-haiku-4-5",
                            "usage": {"input_tokens": 10000, "output_tokens": 2000},
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    res2 = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")
    for w_key in ("today", "7d", "30d", "all"):
        w = res2.windows[w_key]
        assert (
            w.totals.gross_total == 13000
        ), f"window {w_key} expected 13000, got {w.totals.gross_total}"
        assert w.main_totals.gross_total == 1000
        assert w.child_totals.gross_total == 12000
        assert len(w.child_agents) == 1
        assert "toolu_123" in w.child_agents[0].id
        assert w.child_agents[0].usage.gross_total == 12000


@pytest.mark.asyncio
async def test_legacy_turn_completed_without_message_ids_and_cross_day_subagent_new_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for Review Cycle 8 P1 findings through `read_token_usage()`:
    1. Historical `TURN_COMPLETED` event stored in `AgentStreamStore` on `2026-11-28` WITHOUT
       `message_ids` in `usage["children"]["by_thread"]["toolu_123"]` (main=1,000, child=9,000),
       while the main session JSONL has `toolUseResult.agentId="abc"` (with `tool_use_id="toolu_123"`)
       and `subagents/agent-abc.jsonl` has `sub-m1` (9,000 gross on `2026-11-28`).
       `_read_claude_jsonl_turns` + `_attach_claude_subagent_threads` must link `agent-abc` -> `toolu_123`
       via the main JSONL alias map so `11-28` is `10,000` (NOT `19,000`).
    2. When `subagents/agent-abc.jsonl` adds a NEW message `sub-m2` (`3,000` gross) on `2026-11-29`,
       the `3,000` tokens must NOT be subtracted/stuffed into the `2026-11-28` turn (`owner_idx`);
       instead `Today` (`2026-11-29`) must equal `3,000`, `2026-11-28` in `daily_series` must equal
       `10,000`, and `7d`/`30d`/`All` must equal `13,000`.
    """
    import importlib

    runtime_home = tmp_path / "runtime_cycle8"
    state_root = runtime_home / "workspaces"
    fake_home = tmp_path / "fake_home_cycle8"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    fake_home.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)
    monkeypatch.setattr("claude_hub.services.token_usage.local_maso_candidates", lambda: [])

    claude_asid = "sid-legacy-cross-day"
    proj_dir = fake_home / ".claude" / "projects" / "test-proj-c8"
    sub_dir = proj_dir / claude_asid / "subagents"
    sub_dir.mkdir(parents=True)

    write_document(runtime_home / "workspaces" / "index.json", {"workspaces": []})
    write_document(runtime_home / "subagents.json", {"subagents": {}})
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-legacy-c8",
                    "name": "Claude Legacy Subagent Chat",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "agent_session_id": claude_asid,
                    "created_at": "2026-11-28T06:00:00Z",
                }
            ]
        },
    )

    # 1. Persist a historical TURN_COMPLETED on 2026-11-28 WITHOUT `message_ids` in `by_thread`
    store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-legacy-c8")
    await store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-legacy-c8",
            tab_id="tab-legacy-c8",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-legacy-1",
            created_at=datetime(2026, 11, 28, 6, 0, 10, tzinfo=timezone.utc),
            payload={
                "status": "completed",
                "provider": "claude",
                "model": "claude-opus-5-5",
                "usage": {
                    "input": 900,
                    "cached": 0,
                    "output": 100,
                    "reasoning": 0,
                    "total": 1000,
                    "source": "claude",
                    "model": "claude-opus-5-5",
                    "main": {
                        "input": 900,
                        "cached": 0,
                        "output": 100,
                        "reasoning": 0,
                        "total": 1000,
                        "source": "claude",
                        "model": "claude-opus-5-5",
                    },
                    "children": {
                        "input": 8000,
                        "cached": 0,
                        "output": 1000,
                        "reasoning": 0,
                        "total": 9000,
                        "source": "claude",
                        "model": "claude-haiku-4-5",
                        "by_thread": {
                            "toolu_123": {
                                "input": 8000,
                                "cached": 0,
                                "output": 1000,
                                "reasoning": 0,
                                "total": 9000,
                                "source": "claude",
                                "model": "claude-haiku-4-5",
                            }
                        },
                    },
                },
            },
        )
    )

    # 2. Write main JSONL with `toolUseResult.agentId = "abc"` linked to `toolu_123`
    main_jf = proj_dir / f"{claude_asid}.jsonl"
    main_jf.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-28T06:00:01Z",
                        "message": {
                            "id": "main-m1",
                            "model": "claude-opus-5-5",
                            "usage": {"input_tokens": 900, "output_tokens": 100},
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "toolu_123",
                                    "name": "Task",
                                    "input": {},
                                }
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": "2026-11-28T06:00:05Z",
                        "toolUseResult": {"agentId": "abc"},
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "toolu_123",
                                    "content": "Subagent completed",
                                }
                            ],
                        },
                    }
                ),
                json.dumps({"type": "result", "timestamp": "2026-11-28T06:00:06Z"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # 3. Write standalone `subagents/agent-abc.jsonl` with 2026-11-28 message (9,000 gross)
    sub_jf = sub_dir / "agent-abc.jsonl"
    sub_jf.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-28T06:00:03Z",
                "isSidechain": True,
                "agentId": "abc",
                "message": {
                    "id": "sub-m1",
                    "model": "claude-haiku-4-5",
                    "usage": {"input_tokens": 8000, "output_tokens": 1000},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    res1 = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")
    assert res1.windows["today"].totals.gross_total == 0
    for w_key in ("7d", "30d", "all"):
        w = res1.windows[w_key]
        assert (
            w.totals.gross_total == 10000
        ), f"window {w_key} expected 10000, got {w.totals.gross_total}"
        assert w.main_totals.gross_total == 1000
        assert w.child_totals.gross_total == 9000
        assert len(w.child_agents) == 1
        assert "toolu_123" in w.child_agents[0].id
        assert "agent-abc" not in w.child_agents[0].id

    # 4. Append a NEW message on 2026-11-29 (3,000 gross) to `subagents/agent-abc.jsonl`
    sub_jf.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-28T06:00:03Z",
                        "isSidechain": True,
                        "agentId": "abc",
                        "message": {
                            "id": "sub-m1",
                            "model": "claude-haiku-4-5",
                            "usage": {"input_tokens": 8000, "output_tokens": 1000},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-29T06:00:03Z",
                        "isSidechain": True,
                        "agentId": "abc",
                        "message": {
                            "id": "sub-m2",
                            "model": "claude-haiku-4-5",
                            "usage": {"input_tokens": 2500, "output_tokens": 500},
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    res2 = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")
    assert res2.windows["today"].totals.gross_total == 3000
    assert res2.windows["today"].child_totals.gross_total == 3000
    for w_key in ("7d", "30d", "all"):
        w = res2.windows[w_key]
        assert (
            w.totals.gross_total == 13000
        ), f"window {w_key} expected 13000, got {w.totals.gross_total}"
        assert w.main_totals.gross_total == 1000
        assert w.child_totals.gross_total == 12000
    by_day = {pt.date: pt.usage.gross_total for pt in res2.daily_series}
    assert by_day["2026-11-28"] == 10000
    assert by_day["2026-11-29"] == 3000

    # 5. Also verify cross-midnight historical TURN_COMPLETED (subagent message at
    # 2026-11-28 23:59:03 Asia/Shanghai = 15:59:03Z, owner TURN_COMPLETED at
    # 2026-11-29 00:00:10 Asia/Shanghai = 16:00:10Z without `message_ids`):
    # the 23:59:03 subagent message is <= owner_dt and must NOT be treated as a
    # new day's message (7d/30d/All must equal 10,000 for this chat, never 19,000).
    mid_asid = "sid-legacy-midnight"
    mid_sub_dir = proj_dir / mid_asid / "subagents"
    mid_sub_dir.mkdir(parents=True)
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-legacy-mid",
                    "name": "Claude Legacy Midnight Subagent Chat",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "agent_session_id": mid_asid,
                    "created_at": "2026-11-28T15:58:00Z",
                }
            ]
        },
    )
    mid_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-legacy-mid")
    await mid_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-legacy-mid",
            tab_id="tab-legacy-mid",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-legacy-mid-1",
            created_at=datetime(2026, 11, 28, 16, 0, 10, tzinfo=timezone.utc),
            payload={
                "status": "completed",
                "provider": "claude",
                "model": "claude-opus-5-5",
                "usage": {
                    "input": 900,
                    "cached": 0,
                    "output": 100,
                    "reasoning": 0,
                    "total": 1000,
                    "source": "claude",
                    "model": "claude-opus-5-5",
                    "main": {
                        "input": 900,
                        "cached": 0,
                        "output": 100,
                        "reasoning": 0,
                        "total": 1000,
                        "source": "claude",
                        "model": "claude-opus-5-5",
                    },
                    "children": {
                        "input": 8000,
                        "cached": 0,
                        "output": 1000,
                        "reasoning": 0,
                        "total": 9000,
                        "source": "claude",
                        "model": "claude-haiku-4-5",
                        "by_thread": {
                            "toolu_mid": {
                                "input": 8000,
                                "cached": 0,
                                "output": 1000,
                                "reasoning": 0,
                                "total": 9000,
                                "source": "claude",
                                "model": "claude-haiku-4-5",
                            }
                        },
                    },
                },
            },
        )
    )
    (proj_dir / f"{mid_asid}.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-28T15:59:01Z",
                        "message": {
                            "id": "mid-main-1",
                            "model": "claude-opus-5-5",
                            "usage": {"input_tokens": 900, "output_tokens": 100},
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "toolu_mid",
                                    "name": "Task",
                                    "input": {},
                                }
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": "2026-11-28T16:00:05Z",
                        "toolUseResult": {"agentId": "xyz"},
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "toolu_mid",
                                    "content": "Subagent completed",
                                }
                            ],
                        },
                    }
                ),
                json.dumps({"type": "result", "timestamp": "2026-11-28T16:00:08Z"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (mid_sub_dir / "agent-xyz.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-28T15:59:03Z",
                "isSidechain": True,
                "agentId": "xyz",
                "message": {
                    "id": "sub-mid-1",
                    "model": "claude-haiku-4-5",
                    "usage": {"input_tokens": 8000, "output_tokens": 1000},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    res3 = await read_token_usage(
        tz="Asia/Shanghai", as_of_date="2026-11-29", chat_id="tab-legacy-mid"
    )
    for w_key in ("today", "7d", "30d", "all"):
        w = res3.windows[w_key]
        assert (
            w.totals.gross_total == 10000
        ), f"window {w_key} expected 10000, got {w.totals.gross_total}"
        assert w.main_totals.gross_total == 1000
        assert w.child_totals.gross_total == 9000
        assert len(w.child_agents) == 1
        assert "toolu_mid" in w.child_agents[0].id
        assert "agent-xyz" not in w.child_agents[0].id

    # 6. Verify that when the main session JSONL upgrades ONLY main usage (1,000 -> 1,050 on
    # `claude-opus-5-5`) while child usage remains `9,000` on `claude-haiku-4-5`, `by_model`
    # preserves BOTH models and sums to `10,050` (not dropping `claude-haiku-4-5` down to 1,050).
    (proj_dir / f"{mid_asid}.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-28T15:59:01Z",
                        "message": {
                            "id": "mid-main-1",
                            "model": "claude-opus-5-5",
                            "usage": {"input_tokens": 900, "output_tokens": 150},
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "toolu_mid",
                                    "name": "Task",
                                    "input": {},
                                }
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": "2026-11-28T16:00:05Z",
                        "toolUseResult": {"agentId": "xyz"},
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "toolu_mid",
                                    "content": "Subagent completed",
                                }
                            ],
                        },
                    }
                ),
                json.dumps({"type": "result", "timestamp": "2026-11-28T16:00:08Z"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    res4 = await read_token_usage(
        tz="Asia/Shanghai", as_of_date="2026-11-29", chat_id="tab-legacy-mid"
    )
    for w_key in ("today", "7d", "30d", "all"):
        w = res4.windows[w_key]
        assert w.totals.gross_total == 10050
        assert w.main_totals.gross_total == 1050
        assert w.child_totals.gross_total == 9000
        m_map = {m.model: m.usage.gross_total for m in w.by_model}
        assert m_map == {"claude-opus-5-5": 1050, "claude-haiku-4-5": 9000}
        assert sum(m_map.values()) == w.totals.gross_total

    # 7. Verify partial child-thread upgrade conservation: when an existing Hub turn has
    # main=1,000 + child thread A=5,000 + child thread B=4,000, and the main JSONL upgrades
    # child thread A to 10,000 (without mentioning B), `new_c_map` merges `{A: 10000, B: 4000}`
    # and recomputes `new_c` (`14,000`) and `by_model` (`1,000 + 14,000 = 15,000`) so `totals`,
    # `by_model`, and `Child Agents` (`A + B = 14,000`) are 100% conserved across all windows.
    part_asid = "sid-partial-child-upgrade"
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-partial-child",
                    "name": "Claude Partial Child Upgrade Chat",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "agent_session_id": part_asid,
                    "created_at": "2026-11-29T06:00:00Z",
                }
            ]
        },
    )
    part_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-partial-child")
    await part_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-partial-child",
            tab_id="tab-partial-child",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-partial-1",
            created_at=datetime(2026, 11, 29, 6, 0, 10, tzinfo=timezone.utc),
            payload={
                "status": "completed",
                "provider": "claude",
                "model": "claude-opus-5-5",
                "usage": {
                    "input": 900,
                    "cached": 0,
                    "output": 100,
                    "reasoning": 0,
                    "total": 1000,
                    "source": "claude",
                    "model": "claude-opus-5-5",
                    "main": {
                        "input": 900,
                        "cached": 0,
                        "output": 100,
                        "reasoning": 0,
                        "total": 1000,
                        "source": "claude",
                        "model": "claude-opus-5-5",
                    },
                    "children": {
                        "input": 8000,
                        "cached": 0,
                        "output": 1000,
                        "reasoning": 0,
                        "total": 9000,
                        "source": "claude",
                        "model": "claude-haiku-4-5",
                        "by_thread": {
                            "toolu_A": {
                                "input": 4500,
                                "cached": 0,
                                "output": 500,
                                "reasoning": 0,
                                "total": 5000,
                                "source": "claude",
                                "model": "claude-haiku-4-5",
                            },
                            "toolu_B": {
                                "input": 3500,
                                "cached": 0,
                                "output": 500,
                                "reasoning": 0,
                                "total": 4000,
                                "source": "claude",
                                "model": "claude-sonnet-4-5",
                            },
                        },
                    },
                },
            },
        )
    )
    (proj_dir / f"{part_asid}.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-29T06:00:01Z",
                        "message": {
                            "id": "part-main-1",
                            "model": "claude-opus-5-5",
                            "usage": {"input_tokens": 900, "output_tokens": 100},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-29T06:00:03Z",
                        "parent_tool_use_id": "toolu_A",
                        "message": {
                            "id": "part-sub-A",
                            "model": "claude-haiku-4-5",
                            "usage": {"input_tokens": 9000, "output_tokens": 1000},
                        },
                    }
                ),
                json.dumps({"type": "result", "timestamp": "2026-11-29T06:00:08Z"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    res5 = await read_token_usage(
        tz="Asia/Shanghai", as_of_date="2026-11-29", chat_id="tab-partial-child"
    )
    for w_key in ("today", "7d", "30d", "all"):
        w = res5.windows[w_key]
        assert w.totals.gross_total == 15000
        assert w.main_totals.gross_total == 1000
        assert w.child_totals.gross_total == 14000
        m_map = {m.model: m.usage.gross_total for m in w.by_model}
        assert m_map == {
            "claude-opus-5-5": 1000,
            "claude-haiku-4-5": 10000,
            "claude-sonnet-4-5": 4000,
        }
        assert sum(m_map.values()) == 15000
        assert sum(ca.usage.gross_total for ca in w.child_agents) == 14000

    # 8. Verify summary-only `child_usage` residual conservation + unequal same-day turn
    # `by_model` splitting:
    # (a) When a metered Hub turn has summary-only `child_usage = 9,000` (`claude-sonnet-4-5`,
    #     no `by_thread` detail) and the matched JSONL turn upgrades `main_usage` (`1,000 -> 1,200`)
    #     while reporting only partial `children_by_thread` (`toolu_A = 5,000` on `claude-haiku-4-5`),
    #     the unexplained `4,000` child residual (`9,000 - 5,000`) is preserved so `child_totals`
    #     stays `9,000` (`totals = 10,200`) and `by_model` sums to `10,200`.
    # (b) When 2 unmetered completed Hub turns on `2026-11-29` share 1 JSONL turn (`main=2,000` on
    #     `claude-opus-5-5`, `child=6,000` on `claude-haiku-4-5`), `day_bm` splits each model's
    #     `(mp, cp)` across the turns so `claude-haiku-4-5` is preserved in `by_model`.
    res_asid = "sid-residual-and-split"
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-res-split",
                    "name": "Claude Residual & Split Chat",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "agent_session_id": res_asid,
                    "created_at": "2026-11-28T06:00:00Z",
                }
            ]
        },
    )
    rs_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-res-split")
    # Day 1 (2026-11-28): metered turn with summary-only child=9,000 (no by_thread)
    await rs_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-res-split",
            tab_id="tab-res-split",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="turn-rs-1",
            created_at=datetime(2026, 11, 28, 6, 0, 10, tzinfo=timezone.utc),
            payload={
                "status": "completed",
                "provider": "claude",
                "model": "claude-opus-5-5",
                "usage": {
                    "input": 900,
                    "cached": 0,
                    "output": 100,
                    "reasoning": 0,
                    "total": 1000,
                    "source": "claude",
                    "model": "claude-opus-5-5",
                    "main": {
                        "input": 900,
                        "cached": 0,
                        "output": 100,
                        "reasoning": 0,
                        "total": 1000,
                        "source": "claude",
                        "model": "claude-opus-5-5",
                    },
                    "children": {
                        "input": 8000,
                        "cached": 0,
                        "output": 1000,
                        "reasoning": 0,
                        "total": 9000,
                        "source": "claude",
                        "model": "claude-sonnet-4-5",
                    },
                },
            },
        )
    )
    # Day 2 (2026-11-29): 2 unmetered completed turns on the same day
    for seq_i, t_id in ((2, "turn-rs-2"), (3, "turn-rs-3")):
        await rs_store.append(
            AgentStreamEvent(
                stream_sequence=seq_i,
                session_id="terminal-tab-tab-res-split",
                tab_id="tab-res-split",
                agent_type=AgentType.CLAUDE,
                type=AgentStreamEventType.TURN_COMPLETED,
                turn_id=t_id,
                created_at=datetime(2026, 11, 29, 6, 0, seq_i * 10, tzinfo=timezone.utc),
                payload={
                    "status": "completed",
                    "provider": "claude",
                    "model": "claude-opus-5-5",
                },
            )
        )
    (proj_dir / f"{res_asid}.jsonl").write_text(
        "\n".join(
            [
                # Turn 0 on 2026-11-28: main=1,200 (upgraded) + partial child toolu_A=5,000
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-28T06:00:01Z",
                        "message": {
                            "id": "rs-m1",
                            "model": "claude-opus-5-5",
                            "usage": {"input_tokens": 1000, "output_tokens": 200},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-28T06:00:03Z",
                        "parent_tool_use_id": "toolu_A",
                        "message": {
                            "id": "rs-sub-1",
                            "model": "claude-haiku-4-5",
                            "usage": {"input_tokens": 4500, "output_tokens": 500},
                        },
                    }
                ),
                json.dumps({"type": "result", "timestamp": "2026-11-28T06:00:08Z"}),
                # Turn 1 on 2026-11-29 (shared across 2 unmetered Hub turns): main=2,000 + child=6,000
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-29T06:00:05Z",
                        "message": {
                            "id": "rs-m2",
                            "model": "claude-opus-5-5",
                            "usage": {"input_tokens": 1800, "output_tokens": 200},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-29T06:00:07Z",
                        "parent_tool_use_id": "toolu_B",
                        "message": {
                            "id": "rs-sub-2",
                            "model": "claude-haiku-4-5",
                            "usage": {"input_tokens": 5000, "output_tokens": 1000},
                        },
                    }
                ),
                json.dumps({"type": "result", "timestamp": "2026-11-29T06:00:15Z"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    res6 = await read_token_usage(
        tz="Asia/Shanghai", as_of_date="2026-11-29", chat_id="tab-res-split"
    )
    # Today (2026-11-29): 2,000 main (opus) + 6,000 child (haiku) = 8,000
    w_today = res6.windows["today"]
    assert w_today.totals.gross_total == 8000
    assert {m.model: m.usage.gross_total for m in w_today.by_model} == {
        "claude-opus-5-5": 2000,
        "claude-haiku-4-5": 6000,
    }
    # 7d / 30d / All: Day 1 (1,200 + 9,000 = 10,200) + Day 2 (8,000) = 18,200
    for w_key in ("7d", "30d", "all"):
        w = res6.windows[w_key]
        assert w.totals.gross_total == 18200
        assert w.main_totals.gross_total == 3200
        assert w.child_totals.gross_total == 15000
        m_map = {m.model: m.usage.gross_total for m in w.by_model}
        assert m_map == {
            "claude-opus-5-5": 3200,
            "claude-haiku-4-5": 11000,
            "claude-sonnet-4-5": 4000,
        }
        assert sum(m_map.values()) == 18200


@pytest.mark.asyncio
async def test_fetch_maso_session_usage_timeout_and_stale_while_error_snapshot_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `_fetch_maso_session_usage()` uses a 1.5s timeout and retains the last
    successful `(maso_session_usage, maso_session_models)` snapshot per `base_url`:
    1. Uses `timeout=1.5` on `httpx.AsyncClient`.
    2. When both `/api/token-usage` and `/api/sessions` time out or error on a previously
       healthy `base_url`, falls back to the last good snapshot without overwriting
       `_MASO_HTTP_CACHE` with empty dicts or blacklisting `base_url` in `_MASO_DEAD_URL_CACHE`.
    3. When `/api/token-usage` times out while `/api/sessions` succeeds (or vice versa),
       merges the fresh endpoint response with the cached snapshot for the failed endpoint
       (including preserving `updated_at` for daily bucket attribution).
    4. Still caches genuinely unreachable candidate URLs (`prev_snap is None`) in
       `_MASO_DEAD_URL_CACHE`.
    """
    import importlib

    import httpx

    import claude_hub.services.token_usage as tu_mod

    runtime_home = tmp_path / "runtime_maso_stale"
    state_root = runtime_home / "workspaces"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)

    live_url = "http://127.0.0.1:18788"
    dead_url = "http://127.0.0.1:18799"
    monkeypatch.setattr(
        "claude_hub.services.token_usage.local_maso_candidates",
        lambda: [live_url, dead_url],
    )
    monkeypatch.setattr("claude_hub.services.token_usage.maso_base_url", lambda _env: live_url)

    observed_timeouts: list[object] = []
    mode = "both_ok"

    class _StatefulMasoClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            observed_timeouts.append(kwargs.get("timeout"))

        async def __aenter__(self) -> "_StatefulMasoClient":
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def get(self, url: str) -> httpx.Response:
            if url.startswith(dead_url):
                raise httpx.ConnectError("Connection refused")
            if mode == "both_timeout":
                raise httpx.ReadTimeout("Read timed out")
            if url.endswith("/api/token-usage"):
                if mode == "tu_timeout_sess_ok":
                    raise httpx.ReadTimeout("token-usage timed out")
                prompt_tok = 40000 if mode == "tu_ok_sess_timeout" else 30000
                total_tok = 15000 if mode == "tu_ok_sess_timeout" else 10000
                return httpx.Response(
                    200,
                    json={
                        "by_session": {
                            "maso-stale-sid": {
                                "prompt_tokens": prompt_tok,
                                "cached_tokens": 25000,
                                "completion_tokens": 5000,
                                "total_tokens": total_tok,
                            }
                        }
                    },
                )
            if url.endswith("/api/sessions"):
                if mode == "tu_ok_sess_timeout":
                    raise httpx.ReadTimeout("sessions timed out")
                model_name = (
                    "maso:model-beta" if mode == "tu_timeout_sess_ok" else "maso:model-alpha"
                )
                return httpx.Response(
                    200,
                    json={
                        "sessions": [
                            {
                                "session_id": "maso-stale-sid",
                                "model": model_name,
                                # 2026-11-29 06:00:00 UTC
                                "updated_at": 1795932000.0,
                            }
                        ]
                    },
                )
            return httpx.Response(404)

    monkeypatch.setattr("claude_hub.services.token_usage.httpx.AsyncClient", _StatefulMasoClient)

    clock = [1000.0]
    monkeypatch.setattr("claude_hub.services.token_usage.time.monotonic", lambda: clock[0])

    # 1. Initial successful poll
    u1, m1, sig1 = await tu_mod._fetch_maso_session_usage([live_url, dead_url])
    assert observed_timeouts and all(t == 1.5 for t in observed_timeouts)
    assert "maso-stale-sid" in u1
    assert u1["maso-stale-sid"]["total"] == 10000
    assert "updated_at" in u1["maso-stale-sid"]
    assert m1["maso-stale-sid"] == "maso:model-alpha"
    assert dead_url in tu_mod._MASO_DEAD_URL_CACHE
    assert live_url not in tu_mod._MASO_DEAD_URL_CACHE

    # 2. Both endpoints time out after TTL expiry -> fallback to snapshot, never blacklist live_url
    clock[0] += 10.0
    mode = "both_timeout"
    u2, m2, sig2 = await tu_mod._fetch_maso_session_usage([live_url, dead_url])
    assert u2 == u1
    assert m2 == m1
    assert sig2 == sig1
    assert live_url not in tu_mod._MASO_DEAD_URL_CACHE

    # 3. /api/token-usage times out while /api/sessions succeeds with updated model
    clock[0] += 10.0
    mode = "tu_timeout_sess_ok"
    u3, m3, _ = await tu_mod._fetch_maso_session_usage([live_url, dead_url])
    assert u3["maso-stale-sid"]["total"] == 10000
    assert m3["maso-stale-sid"] == "maso:model-beta"
    assert live_url not in tu_mod._MASO_DEAD_URL_CACHE

    # 4. /api/token-usage succeeds with higher tokens while /api/sessions times out
    clock[0] += 10.0
    mode = "tu_ok_sess_timeout"
    u4, m4, _ = await tu_mod._fetch_maso_session_usage([live_url, dead_url])
    assert u4["maso-stale-sid"]["input"] == 40000
    assert u4["maso-stale-sid"]["total"] == 20000  # (40000 - 25000) + 5000
    assert u4["maso-stale-sid"].get("updated_at") == u1["maso-stale-sid"]["updated_at"]
    assert m4["maso-stale-sid"] == "maso:model-beta"
    assert live_url not in tu_mod._MASO_DEAD_URL_CACHE


def test_recover_retired_workspace_sessions_skips_terminal_tabs_shell_bound_to_existing_chat() -> (
    None
):
    """When ``workspaces/terminal-tabs/agent_streams/<sid>`` has an empty/residual
    stream whose ``orig_tab_id`` is already present in ``session_meta``'s
    ``chat_id`` set (for example, bound to a workspace session),
    ``recover_retired_workspace_sessions`` must skip creating a duplicate
    ``workspace_id='terminal-tabs'`` shell entry."""
    from claude_hub.services.token_usage_helpers import (
        _StreamUsageData,
        _TurnUsageRecord,
        recover_retired_workspace_sessions,
    )

    session_meta = {
        "claude-hub-agent-99": {
            "chat_id": "tab-shared-123",
            "session_id": "claude-hub-agent-99",
            "title": "Agent 99",
            "provider": "maso",
            "model": "maso:model-a",
            "surface": "workspace_session",
            "role": "worker",
            "workspace_id": "ws-real",
            "workspace_name": "Real Workspace",
            "archived": False,
            "parent_chat_id": None,
            "agent_session_id": "asid-99",
            "created_at": "2026-12-01T00:00:00Z",
        }
    }
    streams_by_session = {
        "terminal-tab-tab-shared-123": _StreamUsageData(
            session_id="terminal-tab-tab-shared-123",
            stream_name="workspaces/terminal-tabs/agent_streams/terminal-tab-tab-shared-123",
            turns=[
                _TurnUsageRecord(
                    turn_id="t-shell-1",
                    sequence=1,
                    created_at="2026-12-01T00:01:00Z",
                    status="completed",
                    provider="maso",
                    model="maso:model-a",
                    metered=False,
                    tab_id="tab-shared-123",
                )
            ],
        )
    }
    recover_retired_workspace_sessions(session_meta, {}, streams_by_session, {})
    assert "terminal-tab-tab-shared-123" not in session_meta


def test_adapters_consume_turn_usage_and_codex_pre_turn_child_scope_preservation() -> None:
    """Verify runtime persistence helpers across Claude, MASO, Antigravity, and Codex adapters:
    1. consume_turn_usage(ctx) returns accumulated in-flight main + child usage when a turn is
       cancelled, fails, or completes on EOF before a provider completion event.
    2. CodexOwnershipMixin._ensure_turn_usage_scope preserves child thread usage accumulated under
       (run_epoch, None) when ctx.turn_id is subsequently bound.
    3. ClaudeJsonlAdapter extracts toolUseResult.usage as fallback child thread usage when a
       subagent has no sidechain rows, and drops the fallback when real sidechain rows exist.
    """
    from claude_hub.services.agent_stream.antigravity_events import (
        AntigravityEventAdapter,
    )
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter
    from claude_hub.services.agent_stream.maso_events import MasoEventAdapter

    # 1. ClaudeJsonlAdapter: toolUseResult.usage fallback + consume_turn_usage
    c_adapter = ClaudeJsonlAdapter()
    c_ctx = NormalizeContext(
        session_id="s-claude",
        tab_id="t-claude",
        agent_type=AgentType.CLAUDE,
        run_epoch=1,
        turn_id="turn-c1",
    )
    c_adapter.normalize_line(
        {
            "type": "assistant",
            "message": {
                "id": "m-main-1",
                "model": "claude-opus-4-6",
                "usage": {"input_tokens": 1000, "output_tokens": 200},
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_sub1",
                        "name": "Task",
                        "input": {},
                    }
                ],
            },
        },
        c_ctx,
    )
    c_adapter.normalize_line(
        {
            "type": "user",
            "toolUseResult": {
                "agentId": "sub1",
                "usage": {"input_tokens": 3000, "output_tokens": 500},
            },
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_sub1",
                        "content": "ok",
                    }
                ],
            },
        },
        c_ctx,
    )
    flushed_c = c_adapter.consume_turn_usage(c_ctx)
    assert flushed_c is not None
    assert flushed_c["main"]["total"] == 1200
    assert flushed_c["children"]["total"] == 3500
    assert flushed_c["total"] == 1200
    assert c_adapter.consume_turn_usage(c_ctx) is None

    # 1b. Claude normal result with modelUsage already including toolUseResult child usage + multi-block user
    c_ctx2 = NormalizeContext(
        session_id="s-claude-2",
        tab_id="t-claude-2",
        agent_type=AgentType.CLAUDE,
        run_epoch=1,
        turn_id="turn-c2",
    )
    c_adapter.normalize_line(
        {
            "type": "assistant",
            "message": {
                "id": "msg-main-2",
                "model": "claude-sonnet-4-5",
                "usage": {"input_tokens": 1000, "output_tokens": 200},
                "content": [
                    {"type": "tool_use", "id": "toolu_a", "name": "Task", "input": {}},
                    {"type": "tool_use", "id": "toolu_b", "name": "Task", "input": {}},
                ],
            },
        },
        c_ctx2,
    )
    c_adapter.normalize_line(
        {
            "type": "user",
            "toolUseResult": {
                "agentId": "ab02",
                "usage": {"input_tokens": 3000, "output_tokens": 500},
            },
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_a", "content": "ok1"},
                    {"type": "tool_result", "tool_use_id": "toolu_b", "content": "ok2"},
                ],
            },
        },
        c_ctx2,
    )
    res_ev = c_adapter.normalize_line(
        {
            "type": "result",
            "subtype": "success",
            "usage": {"input_tokens": 1000, "output_tokens": 200},
            "modelUsage": {
                "claude-sonnet-4-5": {"inputTokens": 4000, "outputTokens": 700},
            },
        },
        c_ctx2,
    )
    assert len(res_ev) == 1
    u_c2 = res_ev[0].payload["usage"]
    assert u_c2["main"]["total"] == 1200
    assert u_c2["children"]["total"] == 3500
    assert u_c2["by_model"]["claude-sonnet-4-5"]["total"] == 4700

    # 1c. Heterogeneous-model Claude toolUseResult.usage without "model" field (Sonnet 1,200 + Haiku 3,500)
    from claude_hub.services.token_usage_helpers import (
        _parse_turn_completed_event,
        _sum_acc,
    )

    c_ctx3 = NormalizeContext(
        session_id="s-claude-3",
        tab_id="t-claude-3",
        agent_type=AgentType.CLAUDE,
        run_epoch=1,
        turn_id="turn-c3",
    )
    c_adapter.normalize_line(
        {
            "type": "assistant",
            "message": {
                "id": "msg-main-3",
                "model": "claude-sonnet-4-5",
                "usage": {"input_tokens": 1000, "output_tokens": 200},
                "content": [{"type": "tool_use", "id": "toolu_h1", "name": "Task", "input": {}}],
            },
        },
        c_ctx3,
    )
    c_adapter.normalize_line(
        {
            "type": "user",
            "toolUseResult": {
                "agentId": "ab03",
                "usage": {"input_tokens": 3000, "output_tokens": 500},
            },
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_h1", "content": "ok"}],
            },
        },
        c_ctx3,
    )
    res_ev3 = c_adapter.normalize_line(
        {
            "type": "result",
            "subtype": "success",
            "usage": {"input_tokens": 1000, "output_tokens": 200},
            "modelUsage": {
                "claude-sonnet-4-5": {"inputTokens": 1000, "outputTokens": 200},
                "claude-haiku-4-5": {"inputTokens": 3000, "outputTokens": 500},
            },
        },
        c_ctx3,
    )
    assert len(res_ev3) == 1
    parsed_t3 = _parse_turn_completed_event(res_ev3[0].model_dump(mode="json"))
    assert parsed_t3 is not None
    assert parsed_t3.main_usage.gross_total == 1200
    assert parsed_t3.child_usage.gross_total == 3500
    assert parsed_t3.by_model["claude-sonnet-4-5"][0].gross_total == 1200
    assert parsed_t3.by_model["claude-sonnet-4-5"][1].gross_total == 0
    assert parsed_t3.by_model["claude-haiku-4-5"][0].gross_total == 0
    assert parsed_t3.by_model["claude-haiku-4-5"][1].gross_total == 3500
    assert (
        _sum_acc(*(_sum_acc(v[0], v[1]) for v in parsed_t3.by_model.values())).gross_total == 4700
    )

    # 2. MasoEventAdapter & AntigravityEventAdapter: consume_turn_usage on interrupted turn
    m_adapter = MasoEventAdapter()
    m_ctx = NormalizeContext(
        session_id="s-maso",
        tab_id="t-maso",
        agent_type=AgentType.MASO,
        run_epoch=1,
        turn_id="turn-m1",
    )
    m_adapter.normalize_line(
        {
            "type": "post_llm_response",
            "root_agent_id": "maso-root",
            "data": {
                "model": "maso:model-alpha",
                "usage": {
                    "prompt_tokens": 2000,
                    "completion_tokens": 300,
                    "total_tokens": 2300,
                },
            },
        },
        m_ctx,
    )
    flushed_m = m_adapter.consume_turn_usage(m_ctx)
    assert flushed_m is not None
    assert flushed_m["total"] == 2300

    ag_adapter = AntigravityEventAdapter()
    ag_ctx = NormalizeContext(
        session_id="s-ag",
        tab_id="t-ag",
        agent_type=AgentType.ANTIGRAVITY,
        run_epoch=1,
        turn_id="turn-ag1",
    )
    ag_adapter.normalize_line(
        {
            "event": "step_update",
            "step_update": {
                "step_index": 0,
                "step_type": "agent_response",
                "state": "DONE",
                "usage": {
                    "input_tokens": 1500,
                    "output_tokens": 250,
                    "total_tokens": 1750,
                },
            },
        },
        ag_ctx,
    )
    flushed_ag = ag_adapter.consume_turn_usage(ag_ctx)
    assert flushed_ag is not None
    assert flushed_ag["total"] == 1750

    # 3. Codex: child usage arriving under (run_epoch=1, turn_id=None) is preserved when turn_id binds
    x_adapter = CodexJsonlAdapter()
    x_ctx_pre = NormalizeContext(
        session_id="s-codex",
        tab_id="t-codex",
        agent_type=AgentType.CODEX,
        run_epoch=1,
        turn_id=None,
        sub_thread_id="child-thread-1",
    )
    x_adapter._record_codex_usage_update(
        {
            "input_tokens": 4000,
            "cached_input_tokens": 1000,
            "output_tokens": 500,
            "total_tokens": 4500,
        },
        x_ctx_pre,
        sub_thread="child-thread-1",
    )
    x_ctx_bound = NormalizeContext(
        session_id="s-codex",
        tab_id="t-codex",
        agent_type=AgentType.CODEX,
        run_epoch=1,
        turn_id="turn-x1",
        sub_thread_id=None,
    )
    x_adapter._record_codex_usage_update(
        {
            "input_tokens": 2000,
            "cached_input_tokens": 500,
            "output_tokens": 300,
            "total_tokens": 2300,
        },
        x_ctx_bound,
        sub_thread=None,
    )
    flushed_x = x_adapter.consume_turn_usage(x_ctx_bound)
    assert flushed_x is not None
    assert flushed_x["main"]["total"] == 1800
    assert flushed_x["children"]["total"] == 3500
    assert flushed_x["total"] == 1800


@pytest.mark.asyncio
async def test_hub_multilevel_subagents_lineage_archive_and_heterogeneous_task_reviewer_rollup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Hub 1/2-level subagent rollup, lineage_archive recovery after pruning, retired parent
    session tab_id linkage, and subagent-reviewer:sa-<id> heterogeneous task reviewer attribution.
    """
    import importlib

    runtime_home = tmp_path / "runtime_multilevel"
    state_root = runtime_home / "workspaces"
    fake_home = tmp_path / "fake_home_multilevel"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    fake_home.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)
    monkeypatch.setattr("claude_hub.services.token_usage.local_maso_candidates", lambda: [])

    ws_id = "ws-ml-1"
    write_document(
        runtime_home / "workspaces" / "index.json",
        {"workspaces": [{"id": ws_id, "name": "Multilevel WS", "path": "/tmp/ws"}]},
    )
    write_document(
        state_root / ws_id / "state.json",
        {
            "workspace": {"id": ws_id, "name": "Multilevel WS"},
            "sessions": [],  # ws-worker-retired was already cleaned up from state.json["sessions"]
            "tasks": [
                {
                    "id": "task-ml-1",
                    "title": "Multilevel & Reviewer Task",
                    "status": "done",
                    "agent_type": "claude",
                    "session_id": "ws-worker-retired",
                    "review_session_id": "subagent-reviewer:sa-rev-1",
                    "created_at": "2026-11-29T05:00:00Z",
                    "started_at": "2026-11-29T05:00:00Z",
                    "completed_at": "2026-11-29T06:00:00Z",
                }
            ],
        },
    )
    write_document(runtime_home / "tabs.json", {"tabs": []})
    write_document(
        runtime_home / "subagents.json",
        {
            "subagents": {
                "sa-l1": {
                    "id": "sa-l1",
                    "name": "L1 Subagent",
                    "tab_id": "tab-sa-l1",
                    "agent_type": "claude",
                    "model": "claude-sonnet-4-5",
                    "parent_tab_id": "tab-orig-worker",
                    "parent_task_id": "task-ml-1",
                    "created_at": "2026-11-29T05:10:00Z",
                    "closed": True,
                },
                "sa-rev-1": {
                    "id": "sa-rev-1",
                    "name": "Heterogeneous Reviewer Subagent",
                    "tab_id": "tab-sa-rev-1",
                    "agent_type": "codex",
                    "model": "gpt-5.4",
                    "parent_tab_id": None,
                    "created_at": "2026-11-29T05:30:00Z",
                    "closed": True,
                },
            },
            "lineage_archive": {
                "sa-l2": {
                    "id": "sa-l2",
                    "name": "Pruned L2 Subagent",
                    "tab_id": "tab-sa-l2",
                    "agent_type": "claude",
                    "model": "claude-haiku-4-5",
                    "parent_tab_id": "tab-sa-l1",
                    "parent_subagent_id": "sa-l1",
                    "parent_task_id": "task-ml-1",
                    "created_at": "2026-11-29T05:15:00Z",
                    "closed_at": "2026-11-29T05:20:00Z",
                }
            },
        },
    )

    # 1. Retired worker stream (2,000 gross, carrying original tab_id="tab-orig-worker")
    w_store = AgentStreamStore(f"workspaces/{ws_id}", "ws-worker-retired")
    await w_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="ws-worker-retired",
            tab_id="tab-orig-worker",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="t-w1",
            created_at=datetime(2026, 11, 29, 5, 5, 0, tzinfo=timezone.utc),
            payload={
                "status": "completed",
                "provider": "claude",
                "model": "claude-opus-4-6",
                "usage": {
                    "input": 1800,
                    "cached": 0,
                    "output": 200,
                    "total": 2000,
                    "source": "claude",
                },
            },
        )
    )
    # 2. L1 Hub subagent stream (3,000 gross)
    l1_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-sa-l1")
    await l1_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-sa-l1",
            tab_id="tab-sa-l1",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="t-l1",
            created_at=datetime(2026, 11, 29, 5, 12, 0, tzinfo=timezone.utc),
            payload={
                "status": "completed",
                "provider": "claude",
                "model": "claude-sonnet-4-5",
                "usage": {
                    "input": 2500,
                    "cached": 0,
                    "output": 500,
                    "total": 3000,
                    "source": "claude",
                },
            },
        )
    )
    # 3. Pruned L2 Hub subagent stream (5,000 gross)
    l2_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-sa-l2")
    await l2_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-sa-l2",
            tab_id="tab-sa-l2",
            agent_type=AgentType.CLAUDE,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="t-l2",
            created_at=datetime(2026, 11, 29, 5, 18, 0, tzinfo=timezone.utc),
            payload={
                "status": "completed",
                "provider": "claude",
                "model": "claude-haiku-4-5",
                "usage": {
                    "input": 4500,
                    "cached": 0,
                    "output": 500,
                    "total": 5000,
                    "source": "claude",
                },
            },
        )
    )
    # 4. Heterogeneous reviewer subagent stream (subagent-reviewer:sa-rev-1, 4,000 gross)
    rev_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-sa-rev-1")
    await rev_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-sa-rev-1",
            tab_id="tab-sa-rev-1",
            agent_type=AgentType.CODEX,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="t-rev",
            created_at=datetime(2026, 11, 29, 5, 35, 0, tzinfo=timezone.utc),
            payload={
                "status": "completed",
                "provider": "codex",
                "model": "gpt-5.4",
                "usage": {
                    "input": 3500,
                    "cached": 0,
                    "output": 500,
                    "total": 4000,
                    "source": "codex",
                },
            },
        )
    )

    res = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")
    assert res.totals.gross_total == 14000
    assert res.main_totals.gross_total == 2000
    assert res.child_totals.gross_total == 12000
    assert sum(m.usage.gross_total for m in res.by_model) == 14000

    assert len(res.by_task) == 1
    t_sum = res.by_task[0]
    assert t_sum.worker_usage.gross_total == 2000
    assert t_sum.reviewer_usage.gross_total == 4000  # subagent-reviewer:sa-rev-1
    assert (
        t_sum.child_usage.gross_total == 12000
    )  # reviewer (4,000) + L1 (3,000) + pruned L2 (5,000)
    assert t_sum.usage.gross_total == 14000

    assert len(res.by_chat) == 1
    c_sum = res.by_chat[0]
    assert c_sum.session_id == "ws-worker-retired"
    assert c_sum.main_usage.gross_total == 2000
    assert c_sum.child_usage.gross_total == 12000
    assert c_sum.usage.gross_total == 14000
    assert c_sum.child_count == 3
    assert len(res.child_agents) == 3
    assert sum(ca.usage.gross_total for ca in res.child_agents) == 12000
    assert [ca.kind for ca in res.child_agents].count("task_reviewer") == 1
    assert [ca.kind for ca in res.child_agents].count("hub_subagent") == 2

    # Verify workspace_id filter retains closed/pruned L1 and L2 subagents in totals, by_model, by_chat, and by_task
    res_ws = await read_token_usage(workspace_id=ws_id, tz="Asia/Shanghai", as_of_date="2026-11-29")
    assert res_ws.totals.gross_total == 14000
    assert res_ws.main_totals.gross_total == 2000
    assert res_ws.child_totals.gross_total == 12000
    assert sum(m.usage.gross_total for m in res_ws.by_model) == 14000
    assert res_ws.by_chat[0].usage.gross_total == 14000
    assert res_ws.by_task[0].usage.gross_total == 14000


@pytest.mark.asyncio
async def test_provider_native_subagents_maso_codex_cursor_and_claude_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Provider-native subagent reconciliation across MASO, Codex, Cursor, and Claude."""
    import importlib
    import sqlite3
    from typing import Any, Dict, Optional

    runtime_home = tmp_path / "runtime_native_all"
    state_root = runtime_home / "workspaces"
    fake_home = tmp_path / "fake_home_native_all"
    runtime_home.mkdir(parents=True)
    state_root.mkdir(parents=True)
    fake_home.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(runtime_home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(state_root))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", state_root)
    monkeypatch.setattr("claude_hub.services.token_usage.local_maso_candidates", lambda: [])

    # --- 1. MASO parent (maso-p1) + Task child (maso-tc1) + Fork child (maso-fc1) + Fork-of-Fork (maso-fc2) ---
    from claude_hub.services.token_usage_enrichment import _index_maso_sessions_meta

    maso_dir = fake_home / ".maso"
    maso_s_dir = maso_dir / "sessions"
    for s_name in ("maso-p1", "maso-tc1", "maso-fc1", "maso-fc2"):
        (maso_s_dir / s_name).mkdir(parents=True)
    # Warm _index_maso_sessions_meta before index.meta.json files are written inside existing session dirs
    _index_maso_sessions_meta()

    # token_usage.json["by_session"]["maso-p1"] includes parent (2,000) + Task child (3,000) = 5,000
    (maso_dir / "token_usage.json").write_text(
        json.dumps(
            {
                "by_session": {
                    "maso-p1": {
                        "prompt_tokens": 4500,
                        "cached_tokens": 0,
                        "completion_tokens": 500,
                        "total_tokens": 5000,
                    },
                    "maso-fc1": {
                        "prompt_tokens": 1300,
                        "cached_tokens": 0,
                        "completion_tokens": 200,
                        "total_tokens": 1500,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    (maso_s_dir / "maso-p1" / "index.meta.json").write_text(
        json.dumps(
            {
                "id": "maso-p1",
                "created_at": 1795930000.0,
                "updated_at": 1795932000.0,
                "model": "maso:model-alpha",
            }
        ),
        encoding="utf-8",
    )
    parent_msg_raw = (
        '{"messages": [{"id": "m-parent-1", "role": "assistant", "content": "ok", '
        '"response_id": "r1", "created_at": 1795930100.0, '
        '"extra": {"model": "maso:model-alpha", "provider_specific_fields": {"extra": "{\\"k\\":1}", "_token_usage_invalid": true}, '
        '"usage": {"prompt_tokens": 1800, "completion_tokens": 200, "cached_tokens": 0, "total_tokens": 2000}}}]}'
    )
    (maso_s_dir / "maso-p1" / "index.json").write_text(parent_msg_raw, encoding="utf-8")

    # Task child copies m-parent-1 at spawn (1795930500.0) and adds its own m-child-1 (3,000 gross)
    (maso_s_dir / "maso-tc1" / "index.meta.json").write_text(
        json.dumps(
            {
                "id": "maso-tc1",
                "parent_agent_id": "maso-p1",
                "created_at": 1795930500.0,
                "updated_at": 1795931000.0,
                "model": "maso:model-alpha",
            }
        ),
        encoding="utf-8",
    )
    child_msg_raw = (
        '{"messages": ['
        '{"id": "m-parent-1", "role": "assistant", "created_at": 1795930100.0, '
        '"extra": {"model": "maso:model-alpha", "usage": {"prompt_tokens": 1800, "completion_tokens": 200, "total_tokens": 2000}}}, '
        '{"id": "m-child-1", "role": "assistant", "created_at": 1795930600.0, '
        '"extra": {"model": "maso:model-alpha", "provider_specific_fields": {"_token_usage_invalid": true}, '
        '"usage": {"prompt_tokens": 2700, "completion_tokens": 300, "total_tokens": 3000}}}'
        "]}"
    )
    (maso_s_dir / "maso-tc1" / "index.json").write_text(child_msg_raw, encoding="utf-8")

    # Fork child (forked_from="maso-p1", 1,500 gross)
    (maso_s_dir / "maso-fc1" / "index.meta.json").write_text(
        json.dumps(
            {
                "id": "maso-fc1",
                "forked_from": "maso-p1",
                "created_at": 1795931200.0,
                "updated_at": 1795931500.0,
                "model": "maso:model-alpha",
            }
        ),
        encoding="utf-8",
    )
    # Fork-of-Fork child (forked_from="maso-fc1", inherits m-parent-1 (2,000) and adds m-fc2-1 (1,000))
    (maso_s_dir / "maso-fc2" / "index.meta.json").write_text(
        json.dumps(
            {
                "id": "maso-fc2",
                "forked_from": "maso-fc1",
                "created_at": 1795931600.0,
                "updated_at": 1795931800.0,
                "model": "maso:model-alpha",
            }
        ),
        encoding="utf-8",
    )
    fc2_msg_raw = (
        '{"messages": ['
        '{"id": "m-parent-1", "role": "assistant", "created_at": 1795930100.0, '
        '"extra": {"model": "maso:model-alpha", "usage": {"prompt_tokens": 1800, "completion_tokens": 200, "total_tokens": 2000}}}, '
        '{"id": "m-fc2-1", "role": "assistant", "created_at": 1795931700.0, '
        '"extra": {"model": "maso:model-alpha", "usage": {"prompt_tokens": 900, "completion_tokens": 100, "total_tokens": 1000}}}'
        "]}"
    )
    (maso_s_dir / "maso-fc2" / "index.json").write_text(fc2_msg_raw, encoding="utf-8")

    # --- 2. Codex parent (019d0000-0000-7000-8000-000000000001) + native subagent rollout ---
    codex_p1_id = "019d0000-0000-7000-8000-000000000001"
    codex_sub1_id = "019d0000-0000-7000-8000-000000000002"
    codex_dir = fake_home / ".codex" / "sessions" / "2026" / "11" / "29"
    codex_dir.mkdir(parents=True)
    (codex_dir / f"rollout-2026-11-29T05-00-00-{codex_p1_id}.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": "2026-11-29T05:00:00Z",
                        "type": "session_meta",
                        "payload": {
                            "id": codex_p1_id,
                            "timestamp": "2026-11-29T05:00:00Z",
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-11-29T05:00:01Z",
                        "type": "turn_context",
                        "payload": {"model": "gpt-5.4"},
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-11-29T05:00:05Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {
                                    "input_tokens": 1000,
                                    "cached_input_tokens": 0,
                                    "output_tokens": 200,
                                    "total_tokens": 1200,
                                }
                            },
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (codex_dir / f"rollout-2026-11-29T05-01-00-{codex_sub1_id}.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": "2026-11-28T05:01:00Z",
                        "type": "session_meta",
                        "payload": {
                            "id": codex_sub1_id,
                            "source": {
                                "subagent": {"thread_spawn": {"parent_thread_id": codex_p1_id}}
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-11-28T05:01:02Z",
                        "type": "turn_context",
                        "payload": {"model": "gpt-5.4-mini"},
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-11-28T05:01:10Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {
                                    "input_tokens": 800,
                                    "cached_input_tokens": 0,
                                    "output_tokens": 200,
                                    "total_tokens": 1000,
                                }
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-11-29T05:01:10Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {
                                    "input_tokens": 2000,
                                    "cached_input_tokens": 0,
                                    "output_tokens": 500,
                                    "total_tokens": 2500,
                                }
                            },
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # --- 3. Cursor parent (cur-p1, 1,000) + native child (cur-sub1, 1,800) + cancelled subagent (cur-canc, 1,200) ---
    def _write_cursor_store(
        sid_name: str, used_tokens: int, parent_id: Optional[str] = None
    ) -> None:
        s_dir = fake_home / ".cursor" / "chats" / "wshash" / sid_name
        s_dir.mkdir(parents=True)
        db_p = s_dir / "store.db"
        with sqlite3.connect(db_p) as db:
            db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            db.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
            meta_obj: Dict[str, Any] = {
                "agentId": sid_name,
                "latestRootBlobId": "root1",
                "createdAt": 1795930000000,
                "lastUsedModel": "cursor-fast",
            }
            if parent_id:
                meta_obj["subagentInfo"] = {
                    "parentAgentId": parent_id,
                    "rootParentAgentId": parent_id,
                }
            db.execute(
                "INSERT INTO meta VALUES ('0', ?)",
                (json.dumps(meta_obj).encode("utf-8").hex(),),
            )

            def _varint(v: int) -> bytes:
                out = bytearray()
                while v >= 0x80:
                    out.append((v & 0x7F) | 0x80)
                    v >>= 7
                out.append(v)
                return bytes(out)

            inner = b"\x08" + _varint(used_tokens) + b"\x10" + _varint(200000)
            root_blob = b"\x2a" + _varint(len(inner)) + inner
            db.execute("INSERT INTO blobs VALUES ('root1', ?)", (root_blob,))

    _write_cursor_store("cur-p1", 1000)
    _write_cursor_store("cur-sub1", 1800, parent_id="cur-p1")
    _write_cursor_store("cur-canc", 1200)

    # --- 4. Claude session (claude-dup1): duplicate TURN_COMPLETED (1,100 x 2) + toolUseResult.usage (900) ---
    c_proj = fake_home / ".claude" / "projects" / "proj-dup"
    c_proj.mkdir(parents=True)
    (c_proj / "claude-dup1.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": "2026-11-29T05:00:00Z",
                        "message": {"role": "user", "content": "Go"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-11-29T05:00:02Z",
                        "message": {
                            "id": "cd-m1",
                            "model": "claude-opus-4-6",
                            "usage": {"input_tokens": 1000, "output_tokens": 100},
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "toolu_fb",
                                    "name": "Task",
                                    "input": {},
                                }
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": "2026-11-29T05:00:04Z",
                        "toolUseResult": {
                            "agentId": "fb1",
                            "usage": {"input_tokens": 800, "output_tokens": 100},
                        },
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "toolu_fb",
                                    "content": "done",
                                }
                            ],
                        },
                    }
                ),
                json.dumps({"type": "result", "timestamp": "2026-11-29T05:00:05Z"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    write_document(runtime_home / "workspaces" / "index.json", {"workspaces": []})
    write_document(runtime_home / "subagents.json", {"subagents": {}})
    write_document(
        runtime_home / "tabs.json",
        {
            "tabs": [
                {
                    "id": "tab-maso-p1",
                    "name": "MASO Native Subagents",
                    "agent_type": "maso",
                    "session_kind": "chat",
                    "agent_session_id": "maso-p1",
                    "created_at": "2026-11-29T05:00:00Z",
                },
                {
                    "id": "tab-codex-p1",
                    "name": "Codex Native Subagent",
                    "agent_type": "codex",
                    "session_kind": "chat",
                    "agent_session_id": codex_p1_id,
                    "created_at": "2026-11-29T05:00:00Z",
                },
                {
                    "id": "tab-cur-p1",
                    "name": "Cursor Native Subagent",
                    "agent_type": "cursor",
                    "session_kind": "chat",
                    "agent_session_id": "cur-p1",
                    "created_at": "2026-11-29T05:00:00Z",
                },
                {
                    "id": "tab-cur-canc",
                    "name": "Cursor Cancelled Turn",
                    "agent_type": "cursor",
                    "session_kind": "chat",
                    "agent_session_id": "cur-canc",
                    "created_at": "2026-11-29T05:00:00Z",
                },
                {
                    "id": "tab-claude-dup1",
                    "name": "Claude Dup & Fallback",
                    "agent_type": "claude",
                    "session_kind": "chat",
                    "agent_session_id": "claude-dup1",
                    "created_at": "2026-11-29T05:00:00Z",
                },
            ]
        },
    )

    # MASO stream where TURN_COMPLETED already absorbed Task child tokens into main_usage (5,000 main, 0 child)
    mp_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-maso-p1")
    await mp_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-maso-p1",
            tab_id="tab-maso-p1",
            agent_type=AgentType.MASO,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="mp-t1",
            created_at=datetime(2026, 11, 29, 5, 1, 0, tzinfo=timezone.utc),
            payload={
                "status": "completed",
                "provider": "maso",
                "model": "maso:model-alpha",
                "usage": {
                    "input": 4500,
                    "cached": 0,
                    "output": 500,
                    "total": 5000,
                    "source": "maso",
                    "model": "maso:model-alpha",
                },
            },
        )
    )

    # Codex stream with Day-1 child usage (1,000) and a post-restart duplicate emission on Day 1 (1,000 without child model in by_thread, attributed to parent model gpt-5.4 in by_model), plus Day-2 child delta (1,500) in rollout
    xp_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-codex-p1")
    for seq_x, t_x in ((1, "xp-t1"), (2, "xp-t2")):
        await xp_store.append(
            AgentStreamEvent(
                stream_sequence=seq_x,
                session_id="terminal-tab-tab-codex-p1",
                tab_id="tab-codex-p1",
                agent_type=AgentType.CODEX,
                type=AgentStreamEventType.TURN_COMPLETED,
                turn_id=t_x,
                created_at=datetime(2026, 11, 28, 5, 1, 10 + seq_x, tzinfo=timezone.utc),
                payload={
                    "status": "completed",
                    "provider": "codex",
                    "model": "gpt-5.4",
                    "usage": {
                        "input": 0,
                        "cached": 0,
                        "output": 0,
                        "total": 0,
                        "source": "codex",
                        "model": "gpt-5.4",
                        "children": {
                            "input": 1600,
                            "cached": 0,
                            "output": 400,
                            "total": 2000,
                            "source": "codex",
                            "by_thread": {
                                codex_sub1_id: {
                                    "input": 1600,
                                    "cached": 0,
                                    "output": 400,
                                    "total": 2000,
                                    "source": "codex",
                                }
                            },
                        },
                        "by_model": {
                            "gpt-5.4": {
                                "input": 1600,
                                "cached": 0,
                                "output": 400,
                                "total": 2000,
                                "source": "codex",
                            }
                        },
                    },
                },
            )
        )

    # Cursor cancelled turn stream
    cc_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-cur-canc")
    await cc_store.append(
        AgentStreamEvent(
            stream_sequence=1,
            session_id="terminal-tab-tab-cur-canc",
            tab_id="tab-cur-canc",
            agent_type=AgentType.CURSOR,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="tc-canc-1",
            created_at=datetime(2026, 11, 29, 5, 2, 0, tzinfo=timezone.utc),
            payload={"status": "cancelled", "provider": "cursor"},
        )
    )

    # Claude stream with two consecutive duplicate TURN_COMPLETED events (1,100 each)
    cd_store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-claude-dup1")
    for seq_i, t_id in ((1, "cd-t1"), (2, "cd-t2")):
        await cd_store.append(
            AgentStreamEvent(
                stream_sequence=seq_i,
                session_id="terminal-tab-tab-claude-dup1",
                tab_id="tab-claude-dup1",
                agent_type=AgentType.CLAUDE,
                type=AgentStreamEventType.TURN_COMPLETED,
                turn_id=t_id,
                created_at=datetime(2026, 11, 29, 5, 0, 5 + seq_i, tzinfo=timezone.utc),
                payload={
                    "status": "completed",
                    "provider": "claude",
                    "model": "claude-opus-4-6",
                    "usage": {
                        "input": 1000,
                        "cached": 0,
                        "output": 100,
                        "total": 1100,
                        "source": "claude",
                        "model": "claude-opus-4-6",
                    },
                },
            )
        )

    res = await read_token_usage(tz="Asia/Shanghai", as_of_date="2026-11-29")
    chat_map = {c.chat_id: c for c in res.by_chat}

    # 1. MASO: 2,000 main (reclassified from 5,000 absorbed) + 5,500 child (3,000 Task + 1,500 Fork + 1,000 Fork-of-Fork) = 7,500
    m_chat = chat_map["tab-maso-p1"]
    assert m_chat.main_usage.gross_total == 2000
    assert m_chat.child_usage.gross_total == 5500
    assert m_chat.usage.gross_total == 7500
    assert m_chat.child_count == 3

    # 2. Codex: 1,200 main + 2,500 native child rollout (4,000 duplicate stream capped to 2,500; 2,000 on 2026-11-28 + 500 remaining attached or capped to 2,500) = 3,700
    x_chat = chat_map["tab-codex-p1"]
    assert x_chat.main_usage.gross_total == 1200
    assert x_chat.child_usage.gross_total == 2500
    assert x_chat.usage.gross_total == 3700
    assert x_chat.child_count == 1
    assert sum(m.usage.gross_total for m in x_chat.by_model) == 3700

    # 3. Cursor: tab-cur-p1 has 1,000 main + 1,800 native child = 2,800; tab-cur-canc has 1,200
    cur_p_chat = chat_map["tab-cur-p1"]
    assert cur_p_chat.main_usage.gross_total == 1000
    assert cur_p_chat.child_usage.gross_total == 1800
    assert cur_p_chat.usage.gross_total == 2800
    assert chat_map["tab-cur-canc"].usage.gross_total == 1200

    # 4. Claude: duplicate 1,100 is deduplicated to 1,100 main + 900 toolUseResult fallback = 2,000
    c_chat = chat_map["tab-claude-dup1"]
    assert c_chat.main_usage.gross_total == 1100
    assert c_chat.child_usage.gross_total == 900
    assert c_chat.usage.gross_total == 2000

    # Global conservation check: sum(by_model) == totals == main_totals + child_totals == 17,200
    assert res.totals.gross_total == 17200
    assert res.main_totals.gross_total + res.child_totals.gross_total == 17200
    assert sum(m.usage.gross_total for m in res.by_model) == 17200

    # 5. Symmetric _min_accum & compact MASO JSON created_at & rotated metered segment Fork reconciliation
    from claude_hub.services.token_usage_enrichment import _read_maso_session_messages
    from claude_hub.services.token_usage_helpers import _CountersAccum, _min_accum

    acc_a = _CountersAccum(1000, 300, 700, 0, 0, 0, 300, 1000)
    acc_b = _CountersAccum(500, 300, 200, 0, 0, 0, 300, 500)
    min_ab = _min_accum(acc_a, acc_b)
    min_ba = _min_accum(acc_b, acc_a)
    assert min_ab == min_ba
    assert min_ab.uncached_input == 300
    assert min_ab.cached == 200
    assert min_ab.input == 500
    assert min_ab.total == 300

    compact_sid = "maso-compact-ca"
    compact_dir = maso_dir / "sessions" / compact_sid
    compact_dir.mkdir(parents=True)
    (compact_dir / "index.json").write_text(
        json.dumps(
            {
                "id": compact_sid,
                "created_at": 1764392420.0,
                "updated_at": 1764392425.0,
                "messages": [
                    {
                        "id": "parentmsg001",
                        "role": "assistant",
                        "created_at": 1764392405.0,
                        "extra": {"usage": {"prompt_tokens": 500, "completion_tokens": 50}},
                    },
                    {
                        "id": "childmsg002",
                        "role": "assistant",
                        "created_at": 1764392422.0,
                        "extra": {"usage": {"prompt_tokens": 800, "completion_tokens": 100}},
                    },
                ],
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    c_msgs = _read_maso_session_messages(compact_sid, min_ts=1764392410.0)
    assert [m[0] for m in c_msgs] == ["childmsg002"]
