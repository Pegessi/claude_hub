"""Tests for the Antigravity (agy) native transport and stream-json adapter."""

from __future__ import annotations

import asyncio
import importlib
import json
import time
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from claude_hub.models import (
    AgentStreamEvent,
    AgentStreamEventType,
    AgentType,
    ChatMode,
    ExecutionTarget,
    ManagedSession,
    ManagedSessionStatus,
    WorkspaceSessionRole,
)
from claude_hub.services import dot as dot_module
from claude_hub.services.agent_stream.antigravity_events import AntigravityEventAdapter
from claude_hub.services.agent_stream.base import NormalizeContext
from claude_hub.services.agent_stream.native import AntigravityNativeSession
from claude_hub.services.agent_stream.providers import antigravity as antigravity_module
from claude_hub.services.agent_stream.registry import get_adapter
from claude_hub.services.agent_stream.store import AgentStreamStore
from claude_hub.services.agent_stream.tailer import SessionTailer
from tests.test_agent_stream_native import _FakeProcess, _FakeStream


def _session(**overrides: Any) -> ManagedSession:
    base: dict[str, Any] = dict(
        id="sess-1",
        workspace_id="ws-1",
        tab_id="tab-1",
        role=WorkspaceSessionRole.WORKER,
        agent_type=AgentType.ANTIGRAVITY,
        status=ManagedSessionStatus.IDLE,
        title="test",
        workspace_path="/tmp",
        tmux_session="tmux-1",
        target=ExecutionTarget.LOCAL,
        solo_mode=False,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    base.update(overrides)
    return ManagedSession(**base)


def _ctx(turn_id: str = "turn1") -> NormalizeContext:
    return NormalizeContext(
        session_id="sess-1",
        tab_id="tab-1",
        agent_type=AgentType.ANTIGRAVITY,
        run_epoch=1,
        turn_id=turn_id,
    )


# ── registry ─────────────────────────────────────────────────────────────────


def test_registry_adapter() -> None:
    assert get_adapter(AgentType.ANTIGRAVITY) is AntigravityEventAdapter


# ── command construction ─────────────────────────────────────────────────────


def test_command_fresh_minimal() -> None:
    s = AntigravityNativeSession(_session())
    assert s._build_command({}) == [
        "agyx",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
    ]
    assert s._resume_arg() == []


def test_command_model_and_verified_resume() -> None:
    s = AntigravityNativeSession(_session())
    s._persist_conversation_id("conv-42")
    cmd = s._build_command({"ANTIGRAVITY_MODEL": "gemini-3.8-flash-low"})
    assert cmd == [
        "agyx",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
        "--model",
        "gemini-3.8-flash-low",
        "--conversation",
        "conv-42",
    ]
    # Blank model env must not add an empty --model value.
    assert "--model" not in s._build_command({"ANTIGRAVITY_MODEL": "  "})


def test_command_solo_and_plan() -> None:
    from claude_hub.models import SessionKind, TerminalTabCreate
    from claude_hub.services.ttyd_manager import TTYDProcess

    # New Antigravity tabs and processes default to solo_mode=True unless explicitly False.
    default_tab = TerminalTabCreate(
        name="agy", agent_type=AgentType.ANTIGRAVITY, session_kind=SessionKind.CHAT
    )
    assert default_tab.solo_mode is True
    explicit_false_tab = TerminalTabCreate(
        name="agy",
        agent_type=AgentType.ANTIGRAVITY,
        session_kind=SessionKind.CHAT,
        solo_mode=False,
    )
    assert explicit_false_tab.solo_mode is False

    default_proc = TTYDProcess("t-default", 8001, "agy", agent_type=AgentType.ANTIGRAVITY)
    assert default_proc.solo_mode is True
    assert default_proc._antigravity_launch_command() == "agyx --dangerously-skip-permissions"

    non_solo_proc = TTYDProcess(
        "t-nonsolo", 8002, "agy", agent_type=AgentType.ANTIGRAVITY, solo_mode=False
    )
    assert non_solo_proc.solo_mode is False
    assert non_solo_proc._antigravity_launch_command() == "agyx"

    solo = AntigravityNativeSession(_session(solo_mode=True))
    assert "--dangerously-skip-permissions" in solo._build_command({})

    non_solo = AntigravityNativeSession(_session(solo_mode=False))
    assert "--dangerously-skip-permissions" not in non_solo._build_command({})

    plan = AntigravityNativeSession(_session(solo_mode=True, chat_mode=ChatMode.PLAN))
    plan._current_mode = ChatMode.PLAN.value
    plan_cmd = plan._build_command({})
    assert plan_cmd[-2:] == ["--mode", "plan"]
    # Plan mode does not combine with the permission bypass even when solo_mode=True.
    assert "--dangerously-skip-permissions" not in plan_cmd
    # agy makes --mode plan a no-op while slash expansion is disabled; the two
    # flags must never be combined or the UI shows an empty "successful" turn.
    assert "--disable-slash-commands" not in plan_cmd
    # Default (incl. solo) keeps slash expansion disabled headless.
    assert "--disable-slash-commands" in AntigravityNativeSession(_session())._build_command({})


def test_available_modes_probes_agyx_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    import claude_hub.services.agent_stream.native as native_module

    seen: list[tuple[str, str]] = []

    def _probe(binary: str, flag: str) -> bool:
        seen.append((binary, flag))
        return True

    monkeypatch.setattr(native_module, "_help_confirms_plan_mode", _probe)
    s = AntigravityNativeSession(_session())
    modes = s.available_modes()
    assert seen == [("agyx", "--mode")]
    assert [m.id for m in modes] == ["default", "plan"]

    seen.clear()
    monkeypatch.setattr(native_module, "_help_confirms_plan_mode", lambda binary, flag: False)
    assert [m.id for m in s.available_modes()] == ["default"]


def test_stdin_envelope() -> None:
    import json

    s = AntigravityNativeSession(_session())
    assert json.loads(s._build_stdin("hello")) == {
        "event": "user",
        "message": {"content": "hello"},
    }


def test_init_captures_conversation_id() -> None:
    persisted: list[str] = []
    s = AntigravityNativeSession(_session(), conversation_id_persist=persisted.append)
    s.maybe_capture_conversation_id({"event": "init", "conversation_id": "cvt-9"})
    assert s._conversation_id == "cvt-9"
    assert s._conversation_id_verified is True
    assert s._handshake_complete is True
    assert persisted == ["cvt-9"]
    assert s._resume_arg() == ["--conversation", "cvt-9"]
    # Unrelated records are ignored.
    s.maybe_capture_conversation_id({"event": "step_update", "step_update": {}})
    assert s._conversation_id == "cvt-9"


# ── adapter ──────────────────────────────────────────────────────────────────


def _tool_step(index: int, state: str, output: str | None = None) -> dict:
    info = {"name": "run_command", "parameters": {"CommandLine": "ls -la"}}
    if output is not None:
        info["output"] = output
    return {
        "event": "step_update",
        "step_update": {
            "conversation_id": "c1",
            "step_index": index,
            "state": state,
            "step_type": "tool",
            "tool_name": "run_command",
            "tool_info": info,
        },
    }


def test_adapter_tool_timeline_and_text() -> None:
    ad = AntigravityEventAdapter()
    ctx = _ctx()
    records = [
        {"event": "init", "conversation_id": "c1"},
        _tool_step(0, "ACTIVE"),
        _tool_step(0, "DONE", output="Command exited with code 0.\n\nx"),
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "HELLO\n",
            },
        },
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "HELLO\n",
                "num_turns": 1,
                "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
            },
        },
    ]
    events = [e for r in records for e in ad.normalize_line(r, ctx)]
    types = [e.type.value for e in events]
    assert types == [
        "tool_call_started",
        "tool_call_completed",
        "text_delta",
        "turn_completed",
    ]
    completed = events[-1].payload
    assert completed["status"] == "completed"
    assert completed["usage"]["input"] == 10
    assert completed["usage"]["output"] == 2
    # Same call id correlates the ACTIVE/DONE tool pair.
    assert events[0].call_id == events[1].call_id
    assert events[1].payload["status"] == "completed"


def test_adapter_failed_tool_status() -> None:
    ad = AntigravityEventAdapter()
    events = ad.normalize_line(
        _tool_step(3, "DONE", output="Command failed to run: sandbox reset\n"), _ctx()
    )
    assert len(events) == 1
    assert events[0].payload["status"] == "failed"


def test_adapter_result_error() -> None:
    ad = AntigravityEventAdapter()
    out = ad.normalize_line(
        {"event": "result", "result": {"status": "ERROR", "error": "boom"}},
        _ctx("turn2"),
    )
    assert [e.type.value for e in out] == ["error", "turn_completed"]
    assert out[0].payload["message"] == "boom"
    assert out[1].payload["status"] == "failed"


def test_adapter_suppresses_reproduced_1105_false_trailing_api_error_after_completed_reply() -> (
    None
):
    # Exact reproduction of the 2026-11-18 11:05-11:06 CST turn
    # (ebf25788-1524-45ca-92fd-6e04683c848c in tab 7f02320d-538b-4024-bab5-2dcf91ce8d97):
    # 4 tool steps (1247, 1248, 1249, 1251), streamed final answer at step 1252,
    # followed by result with status="ERROR", finished_reason="error", and the stale
    # Turn-1 step 17 error:
    # 'API error (attempt 1): request failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF'
    ad = AntigravityEventAdapter()
    ctx = _ctx("ebf25788-1524-45ca-92fd-6e04683c848c")
    full_reply = (
        "红框里的 `b2-t256`（`B=2`）和 `b4-t3000-partial`（`B=4`）在 **Prefill Stage Breakdown** 表中 "
        "`Attn (μs)`、`MoE (μs)`、`Attn%`、`MoE%` 显示为 `n/a`，原因有两层：\n\n"
        "### 1. 直接原因：这两条 trace 里没有 `forward_ step` NVTX 区间\n"
        "因此没有任何 kernel 落入 `in_fwd` 窗口。"
    )
    stale_eof_error = (
        "API error (attempt 1): request failed: Post "
        '"https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF'
    )
    records = [
        {"event": "init", "conversation_id": "5168cb90-af14-4d60-a821-d00fcb247a2a"},
        _tool_step(1247, "ACTIVE"),
        _tool_step(1247, "DONE", output=""),
        _tool_step(1248, "ACTIVE"),
        _tool_step(1248, "DONE", output="324 lines, 14753 bytes"),
        _tool_step(1249, "ACTIVE"),
        _tool_step(1249, "DONE", output="Command exited with code 0."),
        _tool_step(1251, "ACTIVE"),
        _tool_step(1251, "DONE", output="236 lines, 10945 bytes"),
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1252,
                "state": "ACTIVE",
                "step_type": "agent_response",
                "text_delta": full_reply[:40],
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1252,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": full_reply[40:],
                "usage": {
                    "input_tokens": 291789,
                    "cache_read_tokens": 568983,
                    "output_tokens": 2851,
                    "thinking_tokens": 1619,
                    "total_tokens": 294640,
                },
            },
        },
        {
            "event": "result",
            "result": {
                "conversation_id": "5168cb90-af14-4d60-a821-d00fcb247a2a",
                "status": "ERROR",
                "finished_reason": "error",
                "response": full_reply,
                "error": stale_eof_error,
                "num_turns": 3,
                "usage": {
                    "input_tokens": 5000000,
                    "cache_read_tokens": 120000000,
                    "output_tokens": 540000,
                    "thinking_tokens": 235000,
                    "total_tokens": 5540000,
                },
            },
        },
    ]
    events = [e for r in records for e in ad.normalize_line(r, ctx)]
    assert [e.type.value for e in events if e.type == AgentStreamEventType.ERROR] == []
    text = "".join(e.payload["text"] for e in events if e.type == AgentStreamEventType.TEXT_DELTA)
    assert text == full_reply
    completed = events[-1]
    assert completed.type == AgentStreamEventType.TURN_COMPLETED
    assert completed.payload["status"] == "completed"
    assert completed.payload["usage"]["total"] == 294640


def test_adapter_suppresses_in_turn_retry_error_step_when_followed_by_completed_reply() -> None:
    # Turn 1 scenario (e.g. step 17 error_message followed by step 18..28 retry + full reply):
    # PollPrintmode emits step_update(step_type="error_message", state="ERROR") mid-turn,
    # then agy retries and emits tool steps + final agent_response, and BuildJSONOutput
    # still stamps result.status="ERROR" with the attempt-1 error.
    ad = AntigravityEventAdapter()
    ctx = _ctx("turn-with-in-turn-retry")
    records = [
        {"event": "init", "conversation_id": "conv-retry"},
        _tool_step(16, "ACTIVE"),
        _tool_step(16, "DONE", output="Command exited with code 0."),
        {
            "event": "step_update",
            "step_update": {
                "step_index": 17,
                "state": "ERROR",
                "step_type": "error_message",
            },
        },
        _tool_step(19, "ACTIVE"),
        _tool_step(19, "DONE", output="Command exited with code 0."),
        {
            "event": "step_update",
            "step_update": {
                "step_index": 28,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "已完整拉取并梳理了会话。",
            },
        },
        {
            "event": "result",
            "result": {
                "conversation_id": "conv-retry",
                "status": "ERROR",
                "finished_reason": "error",
                "response": "已完整拉取并梳理了会话。",
                "error": (
                    "API error (attempt 1): request failed: Post "
                    '"https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF'
                ),
                "num_turns": 1,
            },
        },
    ]
    events = [e for r in records for e in ad.normalize_line(r, ctx)]
    assert [e for e in events if e.type == AgentStreamEventType.ERROR] == []
    assert events[-1].type == AgentStreamEventType.TURN_COMPLETED
    assert events[-1].payload["status"] == "completed"


@pytest.mark.parametrize(
    "retry_error",
    [
        'API error (attempt 1): request failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF',
        "API error (attempt 1): request failed: stream idle timeout (5m0s): context deadline exceeded",
        'API error (attempt 2): request failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": unexpected EOF',
        'request failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF',
    ],
)
def test_adapter_suppresses_transient_retry_and_stream_eof_variants_after_reply(
    retry_error: str,
) -> None:
    ad = AntigravityEventAdapter()
    ctx = _ctx("variant-turn")
    records = [
        {
            "event": "step_update",
            "step_update": {
                "step_index": 2,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "Complete answer delivered.",
            },
        },
        {
            "event": "result",
            "result": {
                "status": "ERROR",
                "response": "Complete answer delivered.",
                "error": retry_error,
            },
        },
    ]
    events = [e for r in records for e in ad.normalize_line(r, ctx)]
    assert [e for e in events if e.type == AgentStreamEventType.ERROR] == []
    assert events[-1].payload["status"] == "completed"


def test_adapter_surfaces_error_when_turn_produces_no_answer_or_fails_after_tool() -> None:
    ad = AntigravityEventAdapter()
    eof_err = (
        "API error (attempt 1): request failed: Post "
        '"https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF'
    )
    # 1. Empty reply: genuine turn failure must surface ERROR.
    empty_out = ad.normalize_line(
        {
            "event": "result",
            "result": {"status": "ERROR", "response": "", "error": eof_err},
        },
        _ctx("empty-turn"),
    )
    assert [e.type.value for e in empty_out] == ["error", "turn_completed"]
    assert empty_out[0].payload["message"] == eof_err
    assert empty_out[1].payload["status"] == "failed"

    # 2. Pre-tool text followed by a tool call and then failure with no post-tool reply:
    # pre-tool preamble must NOT mask a post-tool failure.
    post_tool_fail_ctx = _ctx("post-tool-fail")
    records = [
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "Let me check that file first.",
            },
        },
        _tool_step(2, "ACTIVE"),
        _tool_step(2, "DONE", output="Command exited with code 0."),
        {
            "event": "step_update",
            "step_update": {
                "step_index": 3,
                "state": "ERROR",
                "step_type": "error_message",
            },
        },
        {
            "event": "result",
            "result": {
                "status": "ERROR",
                "response": "Let me check that file first.",
                "error": eof_err,
            },
        },
    ]
    events = [e for r in records for e in ad.normalize_line(r, post_tool_fail_ctx)]
    error_events = [e for e in events if e.type == AgentStreamEventType.ERROR]
    assert len(error_events) == 1
    assert error_events[0].payload["message"] == eof_err
    assert events[-1].payload["status"] == "failed"


def test_adapter_surfaces_truncated_response_and_post_response_error_step() -> None:
    ad = AntigravityEventAdapter()
    # 1. agy postResponseFailure appends "(response may be truncated)" when an
    # error step occurred after partial output.
    truncated_ctx = _ctx("truncated")
    truncated_err = (
        "API error (attempt 1): request failed: Post "
        '"https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF '
        "(response may be truncated)"
    )
    records = [
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "Partial answer before cut",
            },
        },
        {
            "event": "result",
            "result": {
                "status": "ERROR",
                "response": "Partial answer before cut",
                "error": truncated_err,
            },
        },
    ]
    events = [e for r in records for e in ad.normalize_line(r, truncated_ctx)]
    assert [e.type.value for e in events] == ["text_delta", "error", "turn_completed"]
    assert events[1].payload["message"] == truncated_err
    assert events[2].payload["status"] == "failed"

    # 2. An error_message step emitted AFTER the last agent_response step without
    # any subsequent recovery response must surface as failed.
    unrecovered_ctx = _ctx("unrecovered")
    unrecovered_records = [
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "Initial response",
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 2,
                "state": "ERROR",
                "step_type": "error_message",
            },
        },
        {
            "event": "result",
            "result": {
                "status": "ERROR",
                "response": "Initial response",
                "error": (
                    "API error (attempt 1): request failed: Post "
                    '"https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF'
                ),
            },
        },
    ]
    unrecovered_events = [
        e for r in unrecovered_records for e in ad.normalize_line(r, unrecovered_ctx)
    ]
    assert [e.type.value for e in unrecovered_events] == [
        "text_delta",
        "error",
        "turn_completed",
    ]
    assert unrecovered_events[-1].payload["status"] == "failed"


def test_adapter_headless_denied_action_is_actionable_failure() -> None:
    # agy headless auto-denies a tool: SUCCESS + denied_actions + empty response.
    ad = AntigravityEventAdapter()
    out = ad.normalize_line(
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "",
                "denied_actions": [{"action": "command", "display_name": "RunCommand"}],
            },
        },
        _ctx("deny"),
    )
    assert [e.type.value for e in out] == ["error", "turn_completed"]
    assert "RunCommand" in out[0].payload["message"]
    assert "Solo Mode" in out[0].payload["message"]
    assert out[1].payload["status"] == "failed"
    # A denied action alongside a real answer does not fail the turn.
    ok = ad.normalize_line(
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "partial answer",
                "denied_actions": [{"action": "command", "display_name": "RunCommand"}],
            },
        },
        _ctx("deny2"),
    )
    assert ok[-1].payload["status"] == "completed"


def test_adapter_unknown_status_is_failure() -> None:
    ad = AntigravityEventAdapter()
    out = ad.normalize_line({"event": "result", "result": {}}, _ctx("weird"))
    assert [e.type.value for e in out] == ["error", "turn_completed"]
    assert out[1].payload["status"] == "failed"


def test_adapter_usage_maps_agy_fields() -> None:
    ad = AntigravityEventAdapter()
    out = ad.normalize_line(
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "x",
                "num_turns": 1,
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 5,
                    "thinking_tokens": 7,
                    "cache_read_tokens": 20,
                    "total_tokens": 85,
                },
            },
        },
        _ctx("usage"),
    )
    completed = next(e for e in out if e.type.value == "turn_completed").payload["usage"]
    assert completed == {
        "input": 120,
        "cached": 20,
        "output": 5,
        "reasoning": 7,
        "total": 105,
        "source": "antigravity",
    }


def test_adapter_result_response_without_step_delta_emits_once() -> None:
    ad = AntigravityEventAdapter()
    ctx = _ctx("turn3")
    out = ad.normalize_line(
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "ONLY HERE",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        },
        ctx,
    )
    assert [e.type.value for e in out] == ["text_delta", "turn_completed"]
    assert out[0].payload["text"] == "ONLY HERE"


def test_adapter_streaming_active_done_fragments() -> None:
    # Some models stream the answer as an ACTIVE prefix fragment plus a DONE
    # suffix fragment; the terminal result.response must not duplicate it.
    ad = AntigravityEventAdapter()
    ctx = _ctx("stream")
    records = [
        {
            "event": "step_update",
            "step_update": {
                "step_index": 0,
                "state": "ACTIVE",
                "step_type": "agent_response",
                "text_delta": "RAW",
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 0,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "PROBE\n",
            },
        },
        {"event": "result", "result": {"status": "SUCCESS", "response": "RAWPROBE\n"}},
    ]
    events = [e for r in records for e in ad.normalize_line(r, ctx)]
    text = [e.payload["text"] for e in events if e.type.value == "text_delta"]
    assert text == ["RAW", "PROBE\n"]
    assert [e.type.value for e in events].count("text_delta") == 2
    assert events[-1].payload["status"] == "completed"


def test_adapter_ignores_unknown_records() -> None:
    ad = AntigravityEventAdapter()
    assert ad.normalize_line({"event": "something_else"}, _ctx()) == []
    assert ad.normalize_line({}, _ctx()) == []
    assert ad.discover_source(_session()) is None


def test_remote_tab_rejected() -> None:
    import pytest

    from claude_hub.models import SessionKind, TerminalTabCreate

    with pytest.raises(ValueError, match="Hub host"):
        TerminalTabCreate(
            name="r",
            agent_type=AgentType.ANTIGRAVITY,
            session_kind=SessionKind.TERMINAL,
            target=ExecutionTarget.REMOTE,
        )


def _usage_result(
    usage: dict[str, Any],
    num_turns: int | None,
    *,
    conversation_id: str = "conversation-1",
) -> dict[str, Any]:
    return {
        "event": "result",
        "result": {
            "conversation_id": conversation_id,
            "status": "SUCCESS",
            "response": "answer",
            "num_turns": num_turns,
            "usage": usage,
        },
    }


def _step_usage(
    index: int,
    usage: dict[str, Any],
    *,
    state: str = "DONE",
    step_type: str = "agent_response",
) -> dict[str, Any]:
    return {
        "event": "step_update",
        "step_update": {
            "step_index": index,
            "state": state,
            "step_type": step_type,
            "usage": usage,
        },
    }


def test_adapter_usage_uses_per_step_totals_across_persistent_turns() -> None:
    adapter = AntigravityEventAdapter()
    first = _ctx("first")
    adapter.normalize_line(_step_usage(1, {"input_tokens": 8878, "output_tokens": 38}), first)
    adapter.normalize_line(_usage_result({"input_tokens": 8878, "output_tokens": 38}, 1), first)
    second = _ctx("second")
    current = {
        "input_tokens": 2184,
        "cache_read_tokens": 6824,
        "output_tokens": 163,
        "thinking_tokens": 108,
        "total_tokens": 2347,
    }
    adapter.normalize_line(_step_usage(3, current), second)
    out = adapter.normalize_line(
        _usage_result({"input_tokens": 11062, "cache_read_tokens": 6824, "output_tokens": 201}, 2),
        second,
    )
    assert out[-1].payload["usage"] == {
        "input": 9008,
        "cached": 6824,
        "output": 163,
        "reasoning": 108,
        "total": 2347,
        "source": "antigravity",
    }


def test_adapter_usage_deduplicates_step_snapshots_and_sums_checkpoints() -> None:
    adapter = AntigravityEventAdapter()
    ctx = _ctx("snapshots")
    adapter.normalize_line(
        _step_usage(4, {"input_tokens": 500, "output_tokens": 1}, state="ACTIVE"), ctx
    )
    final = _step_usage(4, {"input_tokens": 10, "output_tokens": 3, "cache_read_tokens": 20})
    adapter.normalize_line(final, ctx)
    adapter.normalize_line(final, ctx)
    adapter.normalize_line(
        _step_usage(5, {"input_tokens": 2, "output_tokens": 1}, step_type="checkpoint"),
        ctx,
    )
    out = adapter.normalize_line(
        _usage_result({"input_tokens": 9999, "output_tokens": 999}, 9), ctx
    )
    assert out[-1].payload["usage"] == {
        "input": 32,
        "cached": 20,
        "output": 4,
        "reasoning": 0,
        "total": 16,
        "source": "antigravity",
    }


def test_adapter_usage_result_only_fallback_requires_contiguous_counter() -> None:
    adapter = AntigravityEventAdapter()
    first = adapter.normalize_line(
        _usage_result({"input_tokens": 100, "output_tokens": 5}, 1), _ctx("first")
    )
    assert first[-1].payload["usage"]["total"] == 105
    second = adapter.normalize_line(
        _usage_result({"input_tokens": 110, "output_tokens": 8, "cache_read_tokens": 90}, 2),
        _ctx("second"),
    )
    assert second[-1].payload["usage"] == {
        "input": 100,
        "cached": 90,
        "output": 3,
        "reasoning": 0,
        "total": 13,
        "source": "antigravity",
    }
    skipped = adapter.normalize_line(
        _usage_result({"input_tokens": 200, "output_tokens": 20, "cache_read_tokens": 100}, 4),
        _ctx("fourth"),
    )
    assert "usage" not in skipped[-1].payload


@pytest.mark.parametrize("num_turns", [None, 0, True, 5])
def test_adapter_usage_never_charges_unknown_result_baseline(num_turns: Any) -> None:
    adapter = AntigravityEventAdapter()
    out = adapter.normalize_line(
        _usage_result({"input_tokens": 1000, "output_tokens": 500}, num_turns), _ctx()
    )
    assert "usage" not in out[-1].payload


def test_adapter_usage_resume_init_discards_cumulative_baseline() -> None:
    adapter = AntigravityEventAdapter()
    adapter.normalize_line(_usage_result({"input_tokens": 10}, 1), _ctx("before"))
    adapter.normalize_line({"event": "init", "conversation_id": "conversation-1"}, _ctx("resumed"))
    resumed = adapter.normalize_line(_usage_result({"input_tokens": 20}, 2), _ctx("resumed"))
    assert "usage" not in resumed[-1].payload
    following = adapter.normalize_line(_usage_result({"input_tokens": 25}, 3), _ctx("following"))
    assert following[-1].payload["usage"]["input"] == 5


def test_adapter_usage_does_not_diff_across_conversations_or_counter_resets() -> None:
    adapter = AntigravityEventAdapter()
    adapter.normalize_line(_usage_result({"input_tokens": 100}, 1), _ctx("first"))
    other = adapter.normalize_line(
        _usage_result({"input_tokens": 200}, 2, conversation_id="other"), _ctx("other")
    )
    assert "usage" not in other[-1].payload
    reset = adapter.normalize_line(
        _usage_result({"input_tokens": 10}, 3, conversation_id="other"), _ctx("reset")
    )
    assert "usage" not in reset[-1].payload


def test_adapter_usage_cancelled_turn_steps_do_not_leak() -> None:
    adapter = AntigravityEventAdapter()
    adapter.normalize_line(_step_usage(0, {"input_tokens": 1000}), _ctx("cancelled"))
    adapter.normalize_line(_step_usage(0, {"input_tokens": 7}), _ctx("next"))
    out = adapter.normalize_line(_usage_result({}, 3), _ctx("next"))
    assert out[-1].payload["usage"]["input"] == 7


@pytest.mark.parametrize("invalid", [-1, True, "10", 1.5, None])
def test_adapter_usage_rejects_malformed_counter_without_poisoning_step(
    invalid: Any,
) -> None:
    adapter = AntigravityEventAdapter()
    ctx = _ctx()
    adapter.normalize_line(_step_usage(0, {"input_tokens": 7}), ctx)
    adapter.normalize_line(_step_usage(0, {"input_tokens": invalid}), ctx)
    out = adapter.normalize_line(_usage_result({"input_tokens": invalid}, 1), ctx)
    assert out[-1].payload["usage"]["input"] == 7


def test_adapter_usage_zero_step_does_not_fall_back_to_history() -> None:
    adapter = AntigravityEventAdapter()
    ctx = _ctx()
    adapter.normalize_line(_step_usage(0, {"input_tokens": 0}), ctx)
    out = adapter.normalize_line(_usage_result({"input_tokens": 1000}, 5), ctx)
    assert "usage" not in out[-1].payload


def test_adapter_usage_sessions_and_tool_call_ids_remain_independent() -> None:
    adapter = AntigravityEventAdapter()
    first = _ctx("first")
    second = _ctx("second")
    other = NormalizeContext(
        session_id="other-session",
        tab_id="other-tab",
        agent_type=AgentType.ANTIGRAVITY,
        run_epoch=1,
        turn_id="first",
    )
    adapter.normalize_line(_step_usage(0, {"input_tokens": 10}), first)
    adapter.normalize_line(_step_usage(0, {"input_tokens": 20}), other)
    assert adapter.normalize_line(_usage_result({}, 1), first)[-1].payload["usage"]["input"] == 10
    assert adapter.normalize_line(_usage_result({}, 1), other)[-1].payload["usage"]["input"] == 20
    call1 = adapter.normalize_line(_tool_step(0, "ACTIVE"), first)[0]
    call2 = adapter.normalize_line(_tool_step(0, "ACTIVE"), second)[0]
    assert call1.call_id != call2.call_id


class _PersistentInput(_FakeStream):
    def is_closing(self) -> bool:
        return self._closed


class _PersistentProcess(_FakeProcess):
    """Add process liveness to the existing shared stream test double."""

    def __init__(self) -> None:
        super().__init__([])
        self.stdin = _PersistentInput()
        self.pid = 0  # The test double must never address a real process group.
        self.returncode: int | None = None

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def terminate(self) -> None:
        super().terminate()
        self.returncode = -15

    def kill(self) -> None:
        super().kill()
        self.returncode = -9


@pytest.fixture
async def persistent_native(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AntigravityNativeSession, AsyncMock, list[_PersistentProcess]]]:
    processes: list[_PersistentProcess] = []

    async def spawn(*_args: Any, **_kwargs: Any) -> _PersistentProcess:
        process = _PersistentProcess()
        processes.append(process)
        await asyncio.sleep(0)
        return process

    spawn_mock = AsyncMock(side_effect=spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_mock)
    native_module = importlib.import_module("claude_hub.services.agent_stream.native")
    monkeypatch.setattr(native_module, "_models_cache", {})
    monkeypatch.setattr(native_module, "_help_confirms_plan_mode", lambda _binary, _flag: True)
    monkeypatch.setattr(
        native_module,
        "_probe_antigravity_models",
        AsyncMock(return_value=(native_module._static_options("antigravity"), False)),
    )
    monkeypatch.setattr(antigravity_module, "_TURN_RECOVERY_RETRY_DELAYS", (0.01, 0.02))
    native = AntigravityNativeSession(_session())
    monkeypatch.setattr(native, "_prepare_turn_context", AsyncMock(return_value=""))
    try:
        yield native, spawn_mock, processes
    finally:
        await native.stop()


def _emit(process: _PersistentProcess, record: dict[str, Any]) -> None:
    process.stdout.push(json.dumps(record).encode("utf-8") + b"\n")


def _make_tailer(
    native: AntigravityNativeSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> SessionTailer:
    workspace_module = importlib.import_module("claude_hub.services.workspace_manager")
    native_module = importlib.import_module("claude_hub.services.agent_stream.native")
    monkeypatch.setattr(workspace_module, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(native_module.shutil, "which", lambda _binary: "/fake/agyx")
    return SessionTailer(
        workspace_id=native.session.workspace_id,
        session_id=native.session.id,
        adapter=AntigravityEventAdapter(),
        session_getter=lambda: native.session,
        store=AgentStreamStore(native.session.workspace_id, native.session.id),
        native_transport=native,
    )


async def _through_completion(
    queue: asyncio.Queue[AgentStreamEvent],
) -> list[AgentStreamEvent]:
    events: list[AgentStreamEvent] = []
    async with asyncio.timeout(2):
        while True:
            event = await queue.get()
            events.append(event)
            if event.type == AgentStreamEventType.TURN_COMPLETED:
                return events


async def _wait_until(predicate, *, attempts: int = 200, delay: float = 0.01) -> None:
    for _ in range(attempts):
        if predicate():
            return
        # The shared fake stdout reader sleeps briefly per record; yield real
        # time so a stdout-driven init can reach the consumer.
        await asyncio.sleep(delay)
    raise AssertionError("condition was not reached")


def _start_native_consumer(native: AntigravityNativeSession) -> asyncio.Task[None]:
    """Consume stdout records like NativeConsumerMixin does for a live tab."""

    async def consume() -> None:
        while True:
            record = await native.read_line()
            if record is not None:
                native.maybe_capture_conversation_id(record)

    return asyncio.create_task(consume())


async def _stop_native_consumer(task: asyncio.Task[None]) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def test_dot_rotation_reuses_a_fresh_process_before_its_first_turn(
    persistent_native,
) -> None:
    native, spawn, processes = persistent_native
    consumer = _start_native_consumer(native)
    try:
        await native.start()
        _emit(processes[0], {"event": "init", "conversation_id": "fresh-1"})
        await _wait_until(lambda: native._conversation_id_verified)

        assert await native.rotate_conversation() == "fresh-1"
        assert spawn.await_count == 1
        assert native._process is processes[0]
        native.adopt_rotated_conversation("fresh-1")
        assert native._conversation_id == "fresh-1"
        assert native._conversation_id_verified is True
        assert native._resume_arg() == ["--conversation", "fresh-1"]
    finally:
        await _stop_native_consumer(consumer)


async def test_dot_rotation_waits_for_init_on_a_fresh_process(
    persistent_native,
) -> None:
    native, spawn, processes = persistent_native
    persisted: list[str] = []
    native._conversation_id_persist = persisted.append
    consumer = _start_native_consumer(native)
    try:
        await native.start()
        rotation = asyncio.create_task(native.rotate_conversation())
        await _wait_until(lambda: native._rotation_init is not None)
        _emit(processes[0], {"event": "init", "conversation_id": "fresh-2"})

        assert await asyncio.wait_for(rotation, 1) == "fresh-2"
        assert spawn.await_count == 1
        # The candidate is not resumable until Dot adopts the association.
        assert persisted == []
        native.adopt_rotated_conversation("fresh-2")
        assert persisted == ["fresh-2"]
    finally:
        await _stop_native_consumer(consumer)


async def test_dot_rotation_fails_fast_when_the_provider_exits_before_init(
    persistent_native,
) -> None:
    native, _spawn, processes = persistent_native
    consumer = _start_native_consumer(native)
    try:
        await native.start()
        rotation = asyncio.create_task(native.rotate_conversation())
        await _wait_until(lambda: native._rotation_init is not None)
        processes[0].returncode = 1

        with pytest.raises(RuntimeError, match="exited before reporting"):
            await asyncio.wait_for(rotation, 1)
        assert native._started is False
        assert processes[0]._terminated
        assert native._client_requested_stop is True
    finally:
        await _stop_native_consumer(consumer)


async def test_dot_rotation_replaces_a_used_process_and_keeps_the_new_id(
    persistent_native,
) -> None:
    native, spawn, processes = persistent_native
    consumer = _start_native_consumer(native)
    try:
        await native.start()
        _emit(processes[0], {"event": "init", "conversation_id": "old-conv"})
        await _wait_until(lambda: native._conversation_id_verified)
        native._turns_on_process = 1
        persisted: list[str] = []
        native._conversation_id_persist = persisted.append
        old = processes[0]
        rotation = asyncio.create_task(native.rotate_conversation())
        await _wait_until(lambda: len(processes) == 2 and native._rotation_init is not None)
        # The replacement must not resume the conversation it is replacing.
        assert "--conversation" not in spawn.call_args_list[1][0]

        _emit(processes[1], {"event": "init", "conversation_id": "new-conv"})
        assert await asyncio.wait_for(rotation, 1) == "new-conv"
        assert old._terminated or old.stdin.is_closing()
        assert spawn.await_count == 2
        assert native._conversation_id == "new-conv"
        assert persisted == []
        native.adopt_rotated_conversation("new-conv")
        assert native._conversation_id_verified is True
        assert native._resume_arg() == ["--conversation", "new-conv"]
        assert persisted == ["new-conv"]
    finally:
        await _stop_native_consumer(consumer)


async def test_dot_rotation_discard_retires_the_deferred_candidate(
    persistent_native,
) -> None:
    native, _spawn, processes = persistent_native
    consumer = _start_native_consumer(native)
    try:
        await native.start()
        rotation = asyncio.create_task(native.rotate_conversation())
        await _wait_until(lambda: native._rotation_init is not None)
        _emit(processes[0], {"event": "init", "conversation_id": "rejected"})
        assert await asyncio.wait_for(rotation, 1) == "rejected"

        await native.discard_rotated_conversation("rejected")
        assert native._conversation_id is None
        assert native._conversation_id_verified is False
        assert processes[0]._terminated
    finally:
        await _stop_native_consumer(consumer)


async def test_dot_rotation_discard_restores_the_previous_identity(
    persistent_native,
) -> None:
    native, _spawn, processes = persistent_native
    consumer = _start_native_consumer(native)
    try:
        await native.start()
        _emit(processes[0], {"event": "init", "conversation_id": "old-conv"})
        await _wait_until(lambda: native._conversation_id_verified)
        native._turns_on_process = 1
        rotation = asyncio.create_task(native.rotate_conversation())
        await _wait_until(lambda: len(processes) == 2 and native._rotation_init is not None)
        _emit(processes[1], {"event": "init", "conversation_id": "candidate"})
        assert await asyncio.wait_for(rotation, 1) == "candidate"

        await native.discard_rotated_conversation("candidate")
        assert native._conversation_id == "old-conv"
        assert native._conversation_id_verified is True
        assert native._resume_arg() == ["--conversation", "old-conv"]
        assert processes[1]._terminated
    finally:
        await _stop_native_consumer(consumer)


async def test_dot_rotation_timeout_releases_the_unused_process(
    persistent_native, monkeypatch: pytest.MonkeyPatch
) -> None:
    native, _spawn, processes = persistent_native
    monkeypatch.setattr(antigravity_module, "_ROTATION_INIT_TIMEOUT_SECONDS", 0.01)
    await native.start()

    with pytest.raises(RuntimeError, match="did not report a conversation id"):
        await native.rotate_conversation()

    assert native._conversation_id is None
    assert native._conversation_id_verified is False
    assert native._started is False
    assert processes[0]._terminated
    assert native._client_requested_stop is True


async def test_dot_preparation_rotates_antigravity_before_the_first_turn(
    persistent_native, monkeypatch: pytest.MonkeyPatch
) -> None:
    native, spawn, processes = persistent_native
    # Drop the fixture's no-op Dot preparation to exercise the real one.
    monkeypatch.delattr(native, "_prepare_turn_context")
    persisted: list[str] = []
    native._conversation_id_persist = persisted.append
    plan = dot_module.TurnPlan(
        prepared_generation="gen-1",
        rotate=True,
        new_session=True,
        system_pack="PACK",
        turn_pack="TURN",
        delivery_id=None,
        delivered_event_ids=[],
    )
    associated: list[str] = []

    def associate(cid: str, **_kwargs: Any) -> bool:
        associated.append(cid)
        return True

    service = SimpleNamespace(
        is_dot_tab=lambda _tab_id: True,
        prepare_turn=lambda _text, _conversation_id: plan,
        associate_conversation=associate,
        clear_conversation_association=lambda _cid, **_kwargs: True,
        request_rotation=lambda **_kwargs: True,
    )
    monkeypatch.setattr(dot_module, "get_dot_service", lambda: service)
    consumer = _start_native_consumer(native)
    try:
        prepared = asyncio.create_task(native._prepare_turn_context("hello"))
        await _wait_until(lambda: len(processes) == 1 and native._rotation_init is not None)
        _emit(processes[0], {"event": "init", "conversation_id": "dot-conv"})

        assert await asyncio.wait_for(prepared, 1) == "PACK\n\nTURN"
        assert associated == ["dot-conv"]
        assert spawn.await_count == 1
        assert native._conversation_id == "dot-conv"
        assert persisted == ["dot-conv"]
    finally:
        await _stop_native_consumer(consumer)


async def test_persistent_concurrent_start_and_send_share_one_process(
    persistent_native,
) -> None:
    native, spawn, processes = persistent_native
    await asyncio.gather(native.start(), native.start(), native.send_message("hello", []))
    assert spawn.await_count == 1
    assert native._process is processes[0]
    assert native._reader_task is not None and not native._reader_task.done()
    assert len(processes[0].stdin.written) == 1


async def test_persistent_two_turns_preserve_reader_framing_and_guidance(
    persistent_native,
) -> None:
    native, spawn, processes = persistent_native
    await native.send_message("first\n行", [])
    process = processes[0]
    generation = native._stdout_generation
    reader = native._reader_task
    _emit(process, {"event": "init", "conversation_id": "resumable"})
    init = await asyncio.wait_for(native.read_line(), 2)
    native.maybe_capture_conversation_id(init)
    _emit(process, _usage_result({"input_tokens": 10}, 1))
    assert (await asyncio.wait_for(native.read_line(), 2))["event"] == "result"
    native.acknowledge_turn_complete()
    assert native._stdout_generation == generation
    await native.send_message("second", [])
    assert spawn.await_count == 1
    assert native._reader_task is reader
    assert not process.stdin.is_closing()
    assert len(process.stdin.written) == 2
    assert all(chunk.endswith(b"\n") and chunk.count(b"\n") == 1 for chunk in process.stdin.written)
    first, second = [json.loads(chunk) for chunk in process.stdin.written]
    assert "first\n行" in first["message"]["content"]
    assert "<claude_hub_instructions>" in first["message"]["content"]
    assert second["message"]["content"] == "second"
    with pytest.raises(RuntimeError, match="already in flight"):
        await native.send_message("overlap", [])
    assert len(process.stdin.written) == 2
    assert not process._terminated


async def test_persistent_ready_before_init_and_stop_releases_process(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, spawn, processes = persistent_native
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    assert not tailer.native_ready
    await native.start()
    assert tailer.native_ready
    assert native._conversation_id is None
    await native.stop()
    assert processes[0]._terminated or processes[0].stdin.is_closing()
    assert not tailer.native_ready
    await native.start()
    assert spawn.await_count == 2
    assert tailer.native_ready


async def test_persistent_failed_spawn_is_not_ready_and_can_retry(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, spawn, _processes = persistent_native
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    normal_spawn = spawn.side_effect
    spawn.side_effect = FileNotFoundError("agyx")
    with pytest.raises(FileNotFoundError):
        await native.start()
    assert not tailer.native_ready
    assert native._process is None
    spawn.side_effect = normal_spawn
    await native.start()
    assert tailer.native_ready


@pytest.mark.parametrize("changed", ["model", "environment", "solo", "mode"])
async def test_persistent_launch_changes_restart_only_before_next_turn(
    persistent_native, changed: str
) -> None:
    native, spawn, processes = persistent_native
    native.update_env({"ANTIGRAVITY_MODEL": "gemini-example-model-1dd583607df6-high"})
    await native.send_message("first", [])
    native.maybe_capture_conversation_id({"event": "init", "conversation_id": "same-history"})
    native.acknowledge_turn_complete()
    if changed == "model":
        native.update_env({"ANTIGRAVITY_MODEL": "gemini-example-model-1dd583607df6-low"})
    elif changed == "environment":
        native.update_env({**native.session.env, "SSL_CERT_FILE": "/new/test-ca.pem"})
    elif changed == "solo":
        native.session.solo_mode = True
    else:
        await native.set_mode("plan")
    assert spawn.await_count == 1
    await native.send_message("second", [])
    assert spawn.await_count == 2
    assert processes[0]._terminated or processes[0].stdin.is_closing()
    args = list(spawn.await_args.args)
    assert args[args.index("--conversation") + 1] == "same-history"
    if changed == "model":
        assert args[args.index("--model") + 1] == "gemini-example-model-1dd583607df6-low"
    elif changed == "environment":
        assert spawn.await_args.kwargs["env"]["SSL_CERT_FILE"] == "/new/test-ca.pem"
    elif changed == "solo":
        assert "--dangerously-skip-permissions" in args
    else:
        assert args[args.index("--mode") + 1] == "plan"
        assert "--disable-slash-commands" not in args
    native.acknowledge_turn_complete()
    native.update_env(dict(native.session.env))
    await native.send_message("unchanged", [])
    assert spawn.await_count == 2
    if changed == "mode":
        native.acknowledge_turn_complete()
        await native.set_mode("default")
        await native.send_message("default again", [])
        assert spawn.await_count == 3
        assert "--mode" not in spawn.await_args.args
        assert "--disable-slash-commands" in spawn.await_args.args


async def test_persistent_inflight_env_and_mode_change_do_not_replace_process(
    persistent_native,
) -> None:
    native, spawn, processes = persistent_native
    await native.send_message("working", [])
    native.update_env({"ANTIGRAVITY_MODEL": "gemini-example-model-1dd583607df6-low"})
    with pytest.raises(RuntimeError, match="already in flight"):
        await native.send_message("overlap", [])
    with pytest.raises(RuntimeError, match="in flight"):
        await native.set_mode("plan")
    assert spawn.await_count == 1
    assert not processes[0]._terminated


async def test_persistent_cancel_resumes_and_discards_old_generation(
    persistent_native,
) -> None:
    native, spawn, processes = persistent_native
    await native.send_message("working", [])
    native.maybe_capture_conversation_id({"event": "init", "conversation_id": "keep-history"})
    old_generation = native._stdout_generation
    await native._stdout_queue.put((old_generation, {"event": "result", "result": {}}))
    await native._stdout_queue.put((old_generation, None))
    await native.cancel_active_turn()
    assert not native.turn_in_flight
    assert spawn.await_count == 2
    assert processes[0]._terminated
    assert "keep-history" in spawn.await_args.args
    await native.send_message("next", [])
    fresh = {"event": "step_update", "step_update": {"step_index": 2, "state": "DONE"}}
    _emit(processes[1], fresh)
    assert await asyncio.wait_for(native.read_line(), 2) == fresh
    assert spawn.await_count == 2
    assert native.turn_in_flight


async def test_persistent_large_fragmented_records_do_not_wait_for_eof(
    persistent_native,
) -> None:
    native, _spawn, processes = persistent_native
    await native.send_message("hello", [])
    record = {"event": "step_update", "step_update": {"text_delta": "x" * 70000}}
    wire = json.dumps(record).encode() + b"\n"
    processes[0].stdout.push(b"not json\n")
    processes[0].stdout.push(wire[:200])
    processes[0].stdout.push(wire[200:65500])
    processes[0].stdout.push(wire[65500:])
    assert await asyncio.wait_for(native.read_line(), 2) == record
    assert not processes[0]._terminated


async def test_persistent_stdin_failure_does_not_resubmit(persistent_native, monkeypatch) -> None:
    native, spawn, processes = persistent_native
    await native.start()
    monkeypatch.setattr(
        processes[0].stdin, "drain", AsyncMock(side_effect=BrokenPipeError("closed"))
    )
    with pytest.raises(RuntimeError, match="stdin closed") as exc_info:
        await native.send_message("once", [])
    assert isinstance(exc_info.value.__cause__, BrokenPipeError)
    assert spawn.await_count == 1
    assert len(processes[0].stdin.written) == 1
    assert not native.turn_in_flight


async def test_persistent_stop_waits_for_concurrent_start(persistent_native) -> None:
    native, spawn, processes = persistent_native
    entered = asyncio.Event()
    release = asyncio.Event()
    normal_spawn = spawn.side_effect

    async def delayed_spawn(*args: Any, **kwargs: Any) -> _PersistentProcess:
        process = await normal_spawn(*args, **kwargs)
        entered.set()
        await release.wait()
        return cast(_PersistentProcess, process)

    spawn.side_effect = delayed_spawn
    started = asyncio.create_task(native.start())
    stopped: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        stopped = asyncio.create_task(native.stop())
        await asyncio.sleep(0)
        assert not stopped.done()
    finally:
        release.set()
        await asyncio.wait_for(started, 2)
        if stopped is not None:
            await asyncio.wait_for(stopped, 2)
    assert processes[0]._terminated
    assert not native._started
    assert not native._handshake_complete


async def test_persistent_cancel_before_init_reinjects_new_conversation_guidance(
    persistent_native,
) -> None:
    native, spawn, processes = persistent_native
    await native.send_message("first", [])
    await native.cancel_active_turn()
    await native.send_message("second", [])
    assert spawn.await_count == 2
    assert "--conversation" not in spawn.await_args.args
    for process in processes:
        message = json.loads(process.stdin.written[0])["message"]["content"]
        assert "<claude_hub_instructions>" in message


async def test_persistent_tailer_stop_fences_teardown_and_late_result(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, spawn, processes = persistent_native
    native._persist_conversation_id("keep-history")
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    entered = asyncio.Event()
    release = asyncio.Event()
    terminate = native._terminate_subprocess

    async def delayed_terminate(process: asyncio.subprocess.Process, pgid: int) -> None:
        entered.set()
        await release.wait()
        await terminate(process, pgid)

    monkeypatch.setattr(native, "_terminate_subprocess", delayed_terminate)
    next_send: asyncio.Task[None] | None = None
    try:
        await tailer.send_message("working", [], client_turn_id="cancelled")
        generation = native._stdout_generation
        assert await tailer.cancel_turn()
        cancelled = await _through_completion(queue)
        assert cancelled[-1].payload["status"] == "cancelled"
        assert cancelled[-1].turn_id == "cancelled"
        await asyncio.wait_for(entered.wait(), 2)
        next_send = asyncio.create_task(tailer.send_message("next", [], client_turn_id="next"))
        await asyncio.sleep(0)
        assert not next_send.done()
        assert spawn.await_count == 1
        await native._stdout_queue.put((generation, _usage_result({"input_tokens": 9999}, 1)))
        release.set()
        await asyncio.wait_for(next_send, 2)
        assert spawn.await_count == 2
        assert "keep-history" in spawn.await_args.args
        _emit(processes[1], _step_usage(2, {"input_tokens": 7}))
        _emit(processes[1], _usage_result({"input_tokens": 10006}, 2))
        completed = await _through_completion(queue)
        assert completed[-1].payload["status"] == "completed"
        assert completed[-1].payload["usage"]["input"] == 7
        assert completed[-1].turn_id == "next"
        terminal = [
            event
            for event in (await tailer.store.read_since()).events
            if event.type == AgentStreamEventType.TURN_COMPLETED
        ]
        assert [event.turn_id for event in terminal] == ["cancelled", "next"]
        assert not tailer.hard_failed
    finally:
        release.set()
        if next_send is not None:
            await asyncio.wait_for(next_send, 2)
        await tailer.stop()


@pytest.mark.parametrize("active", [False, True])
async def test_persistent_unexpected_eof_fails_closed_without_duplicate_completion(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, active: bool
) -> None:
    native, _spawn, processes = persistent_native
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    await tailer.subscribe()
    try:
        await native.start()
        if active:
            await tailer.send_message("work", [], client_turn_id="eof-turn")
        processes[0].stdout.push(b"")
        assert tailer._task is not None
        await asyncio.wait_for(tailer._task, 2)
        assert tailer.hard_failed
        events = (await tailer.store.read_since()).events
        completions = [
            event for event in events if event.type == AgentStreamEventType.TURN_COMPLETED
        ]
        errors = [event for event in events if event.type == AgentStreamEventType.ERROR]
        assert len(completions) == len(errors) == int(active)
        if active:
            assert completions[0].turn_id == "eof-turn"
            assert completions[0].payload["status"] == "failed"
    finally:
        await tailer.stop()


async def test_persistent_nonzero_eof_preserves_redacted_stderr_detail(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, spawn, processes = persistent_native
    normal_spawn = spawn.side_effect

    async def with_open_stderr(*args: Any, **kwargs: Any) -> _PersistentProcess:
        process = cast(_PersistentProcess, await normal_spawn(*args, **kwargs))
        process.stderr = _FakeStream()
        return process

    spawn.side_effect = with_open_stderr
    proxy_module = importlib.import_module("claude_hub.services.provider_proxy")
    private_url = "http://test-user:private-password@private-proxy.example.test:8080"
    monkeypatch.setattr(proxy_module.settings, "cursor_proxy_url", SecretStr(private_url))
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    await tailer.subscribe()
    try:
        await tailer.send_message("work", [], client_turn_id="failed-turn")
        processes[0].stderr.push(f"certificate verify failed via {private_url}\n".encode())
        processes[0].stderr.push(b"")
        processes[0].returncode = 23
        processes[0].stdout.push(b"")
        assert tailer._task is not None
        await asyncio.wait_for(tailer._task, 2)
        assert tailer.hard_failed
        events = (await tailer.store.read_since()).events
        errors = [event for event in events if event.type == AgentStreamEventType.ERROR]
        failed = [event for event in events if event.type == AgentStreamEventType.TURN_COMPLETED]
        assert len(errors) == len(failed) == 1
        assert errors[0].turn_id == failed[0].turn_id == "failed-turn"
        assert failed[0].payload["status"] == "failed"
        detail = errors[0].payload["message"]
        assert detail == tailer.last_error == native.exit_error
        assert "provider exited with code 23" in detail
        assert "certificate verify failed" in detail
        assert "[REDACTED]" in detail
        assert "test-user" not in detail
        assert "private-password" not in detail
        assert "private-proxy.example.test" not in detail
        assert not native.turn_in_flight
    finally:
        await tailer.stop()


async def test_persistent_idle_stop_closes_stdin_before_wait_and_signal(
    persistent_native, monkeypatch: pytest.MonkeyPatch
) -> None:
    native, _spawn, processes = persistent_native
    await native.start()
    process = processes[0]
    generation = native._stdout_generation
    order: list[str] = []
    close = process.stdin.close
    terminate = process.terminate

    def close_stdin() -> None:
        assert native._stdout_generation > generation
        order.append("close")
        close()

    async def graceful_exit() -> int:
        assert process.stdin.is_closing()
        order.append("wait")
        process.returncode = 0
        return 0

    def signal_process() -> None:
        order.append("signal")
        terminate()

    monkeypatch.setattr(process.stdin, "close", close_stdin)
    monkeypatch.setattr(process, "wait", graceful_exit)
    monkeypatch.setattr(process, "terminate", signal_process)
    await asyncio.wait_for(native.stop(), 1)
    assert order[:2] == ["close", "wait"]
    assert order.index("signal") > 1
    assert native._process is None
    assert native._reader_task is None
    assert not native._started


async def test_persistent_idle_stop_grace_timeout_falls_back_to_signal(
    persistent_native, monkeypatch: pytest.MonkeyPatch
) -> None:
    native, _spawn, processes = persistent_native
    provider_module = importlib.import_module(
        "claude_hub.services.agent_stream.providers.antigravity"
    )
    monkeypatch.setattr(provider_module, "_IDLE_EXIT_GRACE_SECONDS", 0.01)
    await native.start()
    process = processes[0]
    terminated = asyncio.Event()
    grace_cancelled = asyncio.Event()
    terminate = process.terminate

    async def wait_for_signal() -> int:
        try:
            await terminated.wait()
        except asyncio.CancelledError:
            grace_cancelled.set()
            raise
        return -15

    def signal_process() -> None:
        assert process.stdin.is_closing()
        assert grace_cancelled.is_set()
        terminate()
        terminated.set()

    monkeypatch.setattr(process, "wait", wait_for_signal)
    monkeypatch.setattr(process, "terminate", signal_process)
    await asyncio.wait_for(native.stop(), 1)
    assert grace_cancelled.is_set()
    assert terminated.is_set()
    assert native._process is None
    assert native._reader_task is None


async def test_persistent_active_cancel_signals_without_closing_stdin_or_idle_wait(
    persistent_native, monkeypatch: pytest.MonkeyPatch
) -> None:
    native, spawn, processes = persistent_native
    await native.send_message("working", [])
    process = processes[0]
    terminated = asyncio.Event()
    terminate = process.terminate
    order: list[str] = []

    async def wait_after_signal() -> int:
        assert terminated.is_set(), "active cancellation must not wait for an EOF grace period"
        order.append("wait")
        return -15

    def signal_process() -> None:
        assert not process.stdin.is_closing()
        order.append("signal")
        terminate()
        terminated.set()

    monkeypatch.setattr(process, "wait", wait_after_signal)
    monkeypatch.setattr(process, "terminate", signal_process)
    await asyncio.wait_for(native.cancel_active_turn(), 1)
    assert order[0] == "signal"
    assert not process.stdin.is_closing()
    assert spawn.await_count == 2
    assert native._process is processes[1]
    assert not native.turn_in_flight


def _retain_stop_flag_at_current_eof(
    native: AntigravityNativeSession, monkeypatch: pytest.MonkeyPatch
) -> list[bool]:
    observed: list[bool] = []
    get = native._stdout_queue.get

    async def get_with_pending_restart() -> tuple[int, dict[str, Any] | None]:
        generation, record = await get()
        if generation == native._stdout_generation and record is None:
            # Pin the race at read_line's generation check, after the consumer
            # could clear the flag at its loop head. This EOF is the replacement's
            # first record, not the deliberately terminated process's farewell.
            native._client_requested_stop = True
            observed.append(native._client_requested_stop)
        return generation, record

    monkeypatch.setattr(native._stdout_queue, "get", get_with_pending_restart)
    return observed


async def test_persistent_stop_replacement_eof_before_init_fails_idle_tailer(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, spawn, processes = persistent_native
    native._persist_conversation_id("keep-history")
    observed = _retain_stop_flag_at_current_eof(native, monkeypatch)
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("working", [], client_turn_id="stopped")
        assert await tailer.cancel_turn()
        stopped = await _through_completion(queue)
        assert stopped[-1].payload["status"] == "cancelled"
        await asyncio.wait_for(tailer._await_turn_teardown(), 2)
        assert spawn.await_count == 2
        assert processes[1].stdin.written == []
        before = (await tailer.store.read_since()).events
        processes[1].stdout.push(b"")
        assert tailer._task is not None
        await asyncio.wait_for(tailer._task, 2)
        assert observed == [True]
        assert not native._client_requested_stop
        assert tailer.hard_failed
        assert not native.turn_in_flight
        assert (await tailer.store.read_since()).events == before
    finally:
        await tailer.stop()


async def test_persistent_config_replacement_eof_before_init_fails_accepted_turn_once(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, spawn, processes = persistent_native
    native._persist_conversation_id("keep-history")
    observed = _retain_stop_flag_at_current_eof(native, monkeypatch)
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("first", [], client_turn_id="completed")
        _emit(processes[0], _usage_result({"input_tokens": 10}, 1))
        assert (await _through_completion(queue))[-1].payload["status"] == "completed"
        native.update_env({"ANTIGRAVITY_MODEL": "gemini-example-model-1dd583607df6-low"})
        await tailer.send_message("next", [], client_turn_id="replacement-turn")
        assert spawn.await_count == 2
        assert len(processes[1].stdin.written) == 1
        assert native.turn_in_flight
        processes[1].stdout.push(b"")
        assert tailer._task is not None
        await asyncio.wait_for(tailer._task, 2)
        assert observed == [True]
        assert not native._client_requested_stop
        assert tailer.hard_failed
        assert not native.turn_in_flight
        events = (await tailer.store.read_since()).events
        failed = [
            event
            for event in events
            if event.turn_id == "replacement-turn"
            and event.type == AgentStreamEventType.TURN_COMPLETED
        ]
        errors = [
            event
            for event in events
            if event.turn_id == "replacement-turn" and event.type == AgentStreamEventType.ERROR
        ]
        assert len(failed) == len(errors) == 1
        assert failed[0].payload["status"] == "failed"
    finally:
        await tailer.stop()


async def test_persistent_tailer_two_turns_share_process_and_correct_usage(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, spawn, processes = persistent_native
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("first", [], client_turn_id="first")
        _emit(processes[0], {"event": "init", "conversation_id": "conversation-1"})
        _emit(processes[0], _step_usage(1, {"input_tokens": 100, "output_tokens": 5}))
        _emit(processes[0], _usage_result({"input_tokens": 100, "output_tokens": 5}, 1))
        first = await _through_completion(queue)
        assert first[-1].turn_id == "first"
        await tailer.send_message("second", [], client_turn_id="second")
        _emit(
            processes[0],
            _step_usage(3, {"input_tokens": 10, "cache_read_tokens": 90, "output_tokens": 3}),
        )
        _emit(
            processes[0],
            _usage_result({"input_tokens": 110, "cache_read_tokens": 90, "output_tokens": 8}, 2),
        )
        second = await _through_completion(queue)
        assert second[-1].turn_id == "second"
        assert second[-1].payload["usage"]["total"] == 13
        assert [
            event.payload["text"]
            for event in second
            if event.type == AgentStreamEventType.TEXT_DELTA
        ] == ["answer"]
        assert spawn.await_count == 1
        assert tailer.native_ready
        assert not tailer.hard_failed
    finally:
        await tailer.stop()


_VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


async def test_persistent_image_attachments_staged_and_cleaned_on_completion(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, _spawn, processes = persistent_native
    native_module = importlib.import_module("claude_hub.services.agent_stream.native")
    image_dir = tmp_path / "cursor-images"
    image_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(native_module, "_cursor_image_temp_dir", lambda: image_dir)

    assert native.supports_images is True
    assert native.supports_goals is True
    assert native.goal_execution_owner == "hub_managed"
    assert native.goal_usage_quality == "exact"
    await native.send_message("describe this image", [_VALID_PNG])

    staged_files = list(image_dir.glob("agy-img-*.png"))
    assert len(staged_files) == 1
    assert staged_files[0].read_bytes() == _VALID_PNG

    payload = json.loads(processes[0].stdin.written[0])
    content = payload["message"]["content"]
    assert "<<<HUB_IMAGE_ATTACHMENT_V1>>>" in content
    assert str(staged_files[0]) in content
    assert "<<<END_HUB_IMAGE_ATTACHMENT_V1>>>" in content
    assert "describe this image" in content

    native.acknowledge_turn_complete()
    assert not staged_files[0].exists()
    assert list(image_dir.glob("agy-img-*")) == []


async def test_persistent_image_attachments_cleaned_on_cancel_and_reject_invalid_bytes(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, _spawn, processes = persistent_native
    native_module = importlib.import_module("claude_hub.services.agent_stream.native")
    image_dir = tmp_path / "cursor-images"
    image_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(native_module, "_cursor_image_temp_dir", lambda: image_dir)

    with pytest.raises(ValueError, match="unsupported image format"):
        await native.send_message("bad image", [_VALID_PNG, b"not-an-image"])
    assert not native.turn_in_flight
    assert list(image_dir.glob("agy-img-*")) == []

    await native.send_message("cancel this", [_VALID_PNG])
    staged_files = list(image_dir.glob("agy-img-*.png"))
    assert len(staged_files) == 1
    await native.cancel_active_turn()
    assert not native.turn_in_flight
    assert not staged_files[0].exists()
    assert len(processes) == 2


_SAMPLE_AGYX_MODELS = (
    "\x1b[?25l\r⠋ Fetching available models...\rLoading  models...\r\x1b[?25h"
    "gemini-example-model-1d11bad5f3fe-medium\tGemini 3 Carbon (Medium)\n"
    "gemini-example-model-1d11bad5f3fe-high\tGemini 3 Carbon (High)\r\x1b[?25h\n"
    "gemini-example-model-1d11bad5f3fe-low  Gemini 3 Carbon (Low) (default)\n"
    "gemini-example-model-1dd583607df6-high\tGemini 3 Argon (High)\n"
    "gemini-example-model-1d11bad5f3fe-high\tDuplicate Ignored\n"
    "Loading  models...\n"
    "Fetching available models...\n"
    "bad id\tInvalid Slug\n"
)


def test_parse_antigravity_models_handles_pipe_and_tty_rows() -> None:
    native_module = importlib.import_module("claude_hub.services.agent_stream.native")
    options = native_module._parse_antigravity_models(_SAMPLE_AGYX_MODELS)
    assert [(m.id, m.label) for m in options] == [
        ("gemini-example-model-1d11bad5f3fe-medium", "Gemini 3 Carbon (Medium)"),
        ("gemini-example-model-1d11bad5f3fe-high", "Gemini 3 Carbon (High)"),
        ("gemini-example-model-1d11bad5f3fe-low", "Gemini 3 Carbon (Low)"),
        ("gemini-example-model-1dd583607df6-high", "Gemini 3 Argon (High)"),
    ]


async def test_antigravity_prepare_capabilities_probes_agyx_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native_module = importlib.import_module("claude_hub.services.agent_stream.native")
    monkeypatch.setattr(native_module, "_models_cache", {})
    monkeypatch.setattr(native_module, "_help_confirms_plan_mode", lambda _binary, _flag: True)

    class _FakeModelsProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return _SAMPLE_AGYX_MODELS.encode("utf-8"), b"Fetching available models...\n"

        def kill(self) -> None:
            pass

    spawn = AsyncMock(return_value=_FakeModelsProc())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    session = AntigravityNativeSession(_session())
    await session.prepare_capabilities()
    caps = session.capabilities()

    assert spawn.await_count == 1
    assert spawn.await_args is not None
    assert spawn.await_args.args == ("agyx", "models")
    assert caps.metadata_cacheable is True
    assert [(m.id, m.label) for m in caps.available_models] == [
        ("gemini-example-model-1d11bad5f3fe-medium", "Gemini 3 Carbon (Medium)"),
        ("gemini-example-model-1d11bad5f3fe-high", "Gemini 3 Carbon (High)"),
        ("gemini-example-model-1d11bad5f3fe-low", "Gemini 3 Carbon (Low)"),
        ("gemini-example-model-1dd583607df6-high", "Gemini 3 Argon (High)"),
    ]


async def test_antigravity_models_probe_fallback_includes_carbon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native_module = importlib.import_module("claude_hub.services.agent_stream.native")
    monkeypatch.setattr(native_module, "_models_cache", {})
    monkeypatch.setenv(
        "CLAUDE_HUB_ANTIGRAVITY_FALLBACK_MODELS",
        "gemini-example-model-1d11bad5f3fe-high,gemini-example-model-1d11bad5f3fe-medium,gemini-example-model-1d11bad5f3fe-low",
    )

    class _FailedModelsProc:
        returncode = 1

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b"error"

        def kill(self) -> None:
            pass

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=_FailedModelsProc())
    )
    catalog = await native_module.model_catalog_for("antigravity")
    assert catalog.metadata_cacheable is False
    ids = [m.id for m in catalog.options]
    assert "gemini-example-model-1d11bad5f3fe-high" in ids
    assert "gemini-example-model-1d11bad5f3fe-medium" in ids
    assert "gemini-example-model-1d11bad5f3fe-low" in ids

    monkeypatch.setattr(native_module, "_models_cache", {})
    monkeypatch.setattr(
        asyncio,
        "create_subprocess_exec",
        AsyncMock(side_effect=FileNotFoundError("agyx")),
    )
    missing_catalog = await native_module.model_catalog_for("antigravity")
    assert missing_catalog.metadata_cacheable is False
    assert [m.id for m in missing_catalog.options] == ids


async def test_antigravity_models_probe_timeout_and_cancel_kill_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native_module = importlib.import_module("claude_hub.services.agent_stream.native")
    monkeypatch.setattr(native_module, "_models_cache", {})
    monkeypatch.setenv(
        "CLAUDE_HUB_ANTIGRAVITY_FALLBACK_MODELS",
        "gemini-example-model-1d11bad5f3fe-high",
    )
    monkeypatch.setattr(native_module.settings, "antigravity_models_probe_timeout_seconds", 0.05)

    class _HungModelsProc:
        returncode: int | None = None
        killed = False

        async def communicate(self) -> tuple[bytes, bytes]:
            await asyncio.sleep(10)
            return b"", b""

        def kill(self) -> None:
            self.killed = True

    timed_out_proc = _HungModelsProc()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=timed_out_proc))
    catalog = await native_module.model_catalog_for("antigravity")
    assert timed_out_proc.killed is True
    assert catalog.metadata_cacheable is False
    assert "gemini-example-model-1d11bad5f3fe-high" in [m.id for m in catalog.options]

    monkeypatch.setattr(native_module, "_models_cache", {})
    monkeypatch.setattr(native_module.settings, "antigravity_models_probe_timeout_seconds", 10.0)
    cancelled_proc = _HungModelsProc()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=cancelled_proc))
    task = asyncio.create_task(native_module.model_catalog_for("antigravity"))
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled_proc.killed is True


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_antigravity_models_probe_timeout_setting_requires_positive_finite(
    timeout: float,
) -> None:
    from claude_hub.config import Settings

    with pytest.raises(ValueError, match="antigravity_models_probe_timeout_seconds"):
        Settings(_env_file=None, antigravity_models_probe_timeout_seconds=timeout)


async def test_cursor_and_antigravity_cold_probes_run_concurrently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native_module = importlib.import_module("claude_hub.services.agent_stream.native")
    monkeypatch.setattr(native_module, "_models_cache", {})
    monkeypatch.setattr(native_module, "_models_locks", {})
    cursor_entered = asyncio.Event()
    agy_entered = asyncio.Event()

    async def _probe_cursor():
        cursor_entered.set()
        await asyncio.wait_for(agy_entered.wait(), timeout=1.0)
        return native_module._static_options("cursor"), False

    async def _probe_agy():
        agy_entered.set()
        await asyncio.wait_for(cursor_entered.wait(), timeout=1.0)
        return native_module._static_options("antigravity"), False

    monkeypatch.setattr(native_module, "_probe_cursor_models", _probe_cursor)
    monkeypatch.setattr(native_module, "_probe_antigravity_models", _probe_agy)

    cursor_catalog, agy_catalog = await asyncio.gather(
        native_module.model_catalog_for("cursor"),
        native_module.model_catalog_for("antigravity"),
    )
    assert cursor_catalog.options
    assert agy_catalog.options


# ── transient turn recovery & retry guardrails ───────────────────────────────


@pytest.mark.parametrize(
    "error_text",
    [
        "NOT_FOUND (code 404): Requested entity was not found.",
        (
            "agent executor error: generating and executing: transport error "
            "(NotFound, HTTP 404): Requested entity was not found.: "
            "NOT_FOUND (code 404): Requested entity was not found."
        ),
        "DEADLINE_EXCEEDED: context deadline exceeded",
        "API error (attempt 1): request failed: stream idle timeout (5m0s): context deadline exceeded",
        (
            "API error (attempt 1): request failed: Post "
            '"https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF'
        ),
        (
            "API error (attempt 1): request failed: Post "
            '"https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": '
            "unexpected EOF (response may be truncated)"
        ),
        "read tcp 127.0.0.1:41234->127.0.0.1:18123: read: connection reset by peer",
        "proxy EOF while reading response headers",
        "UNAVAILABLE (code 503): Service Unavailable",
        "INTERNAL (code 500): Internal error encountered.",
        "502 Bad Gateway",
        "504 Gateway Timeout",
        "provider exited with code 1",
    ],
)
def test_antigravity_error_classifier_accepts_transient_failures(
    error_text: str,
) -> None:
    from claude_hub.services.agent_stream.antigravity_events import (
        _has_non_retryable_antigravity_error,
        _is_retryable_antigravity_error,
    )

    assert _has_non_retryable_antigravity_error(error_text) is False
    assert _is_retryable_antigravity_error(error_text) is True


@pytest.mark.parametrize(
    "error_text",
    [
        "",
        "   ",
        "Antigravity is not currently available in your location.",
        "UNSUPPORTED_LOCATION: region is not supported",
        "timed out after 10s, skipping keyring auth",
        "authentication failed or timed out",
        "UNAUTHENTICATED (code 401): Request had invalid authentication credentials.",
        "PERMISSION_DENIED (code 403): caller does not have permission",
        "RESOURCE_EXHAUSTED (code 429): Quota exceeded for quota metric",
        "INVALID_ARGUMENT (code 400): model gemini-bogus-123 not found",
        "NOT_FOUND (code 404): model gemini-unknown was not found",
        "Unknown model: gemini-nonexistent",
        "failed to decode stream input: unexpected EOF",
        "headless mode cannot prompt for permission",
        "provider exited with code 23: certificate verify failed",
        "context canceled",
    ],
)
def test_antigravity_error_classifier_rejects_non_retryable_failures(
    error_text: str,
) -> None:
    from claude_hub.services.agent_stream.antigravity_events import (
        _is_retryable_antigravity_error,
    )

    assert _is_retryable_antigravity_error(error_text) is False


async def test_persistent_tailer_recovers_mid_turn_transient_404_with_conversation_continuation(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Reproduce the mr 4563 failure mode: agy runs multiple tool steps on a
    # verified conversation, hits a single upstream HTTP 404 / NOT_FOUND on
    # streamGenerateContent, emits result(status="ERROR") and exits the process.
    # Hub must intercept the transient failure, emit a retrying STATUS event,
    # respawn agyx with --conversation <id>, send a continuation prompt without
    # re-running completed tools, and accumulate token usage across both attempts.
    native, spawn, processes = persistent_native
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    conv_id = "15977d55-7be8-4794-9df2-98c8f52f67be"
    try:
        await tailer.send_message("Review MR 4563", [], client_turn_id="turn-404")
        _emit(processes[0], {"event": "init", "conversation_id": conv_id})
        _emit(processes[0], _tool_step(2, "ACTIVE"))
        _emit(processes[0], _tool_step(2, "DONE", output="SKILL.md content"))
        _emit(processes[0], _tool_step(10, "ACTIVE"))
        _emit(
            processes[0],
            {
                **_tool_step(10, "DONE", output="Command exited with code 0."),
                "step_update": {
                    **_tool_step(10, "DONE", output="Command exited with code 0.")["step_update"],
                    "usage": {
                        "input_tokens": 35975,
                        "cache_read_tokens": 80546,
                        "output_tokens": 1261,
                        "thinking_tokens": 968,
                        "total_tokens": 37236,
                    },
                },
            },
        )
        _emit(
            processes[0],
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 11,
                    "state": "ERROR",
                    "step_type": "error_message",
                },
            },
        )
        _emit(
            processes[0],
            {
                "event": "result",
                "result": {
                    "conversation_id": conv_id,
                    "status": "ERROR",
                    "finished_reason": "error",
                    "response": "",
                    "error": "NOT_FOUND (code 404): Requested entity was not found.",
                    "num_turns": 1,
                },
            },
        )
        processes[0].returncode = 1
        processes[0].stdout.push(b"")

        await _wait_until(lambda: len(processes) == 2 and len(processes[1].stdin.written) == 1)
        assert spawn.await_count == 2
        retry_args = list(spawn.call_args_list[1].args)
        assert "--conversation" in retry_args
        assert retry_args[retry_args.index("--conversation") + 1] == conv_id
        continuation_msg = json.loads(processes[1].stdin.written[0])["message"]["content"]
        assert continuation_msg == antigravity_module._RECOVERY_CONTINUE_PROMPT
        assert "Review MR 4563" not in continuation_msg

        _emit(processes[1], {"event": "init", "conversation_id": conv_id})
        _emit(processes[1], _tool_step(12, "ACTIVE"))
        _emit(processes[1], _tool_step(12, "DONE", output="diff output"))
        _emit(
            processes[1],
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 13,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "MR 4563 review completed after automatic continuation.",
                    "usage": {
                        "input_tokens": 10000,
                        "cache_read_tokens": 90000,
                        "output_tokens": 500,
                        "thinking_tokens": 200,
                        "total_tokens": 10500,
                    },
                },
            },
        )
        _emit(
            processes[1],
            {
                "event": "result",
                "result": {
                    "conversation_id": conv_id,
                    "status": "SUCCESS",
                    "response": "MR 4563 review completed after automatic continuation.",
                    "num_turns": 2,
                },
            },
        )

        events = await _through_completion(queue)
        assert [e for e in events if e.type == AgentStreamEventType.ERROR] == []
        status_events = [e for e in events if e.type == AgentStreamEventType.STATUS]
        assert len(status_events) == 1
        assert status_events[0].payload["provider_status"] == "retrying"
        assert status_events[0].payload["attempt"] == 1
        assert status_events[0].payload["max_attempts"] == 2
        assert status_events[0].payload["resumed"] is True
        assert status_events[0].payload["continuation"] is True
        assert "NOT_FOUND (code 404)" in status_events[0].payload["text"]

        completions = [e for e in events if e.type == AgentStreamEventType.TURN_COMPLETED]
        assert len(completions) == 1
        assert completions[0].turn_id == "turn-404"
        assert completions[0].payload["status"] == "completed"
        usage = completions[0].payload["usage"]
        # Attempt 0: input=35975+80546=116521, cached=80546, output=1261, reasoning=968, total=37236
        # Attempt 1: input=10000+90000=100000, cached=90000, output=500, reasoning=200, total=10500
        assert {
            key: usage[key]
            for key in (
                "input",
                "cached",
                "output",
                "reasoning",
                "total",
                "last_call_input_tokens",
                "last_call_cache_hit_ratio",
                "effective_compaction_count",
                "source",
            )
        } == {
            "input": 216521,
            "cached": 170546,
            "output": 1761,
            "reasoning": 1168,
            "total": 47736,
            "last_call_input_tokens": 100000,
            "last_call_cache_hit_ratio": 0.9,
            "effective_compaction_count": 0,
            "source": "antigravity",
        }
        assert usage["recent_step_ttft_ms"] > 0
        assert usage["baseline_step_ttft_ms"] > 0
        assert not tailer.hard_failed
    finally:
        await tailer.stop()


@pytest.mark.parametrize(
    ("failure_mode", "error_text"),
    [
        ("result_error", "DEADLINE_EXCEEDED: context deadline exceeded"),
        (
            "result_error",
            "API error (attempt 1): request failed: Post "
            '"https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": '
            "unexpected EOF (response may be truncated)",
        ),
        ("result_error", "UNAVAILABLE (code 503): Service Unavailable"),
        ("result_error", "INTERNAL (code 500): Internal error encountered."),
        ("mid_turn_eof", "read: connection reset by peer"),
        ("abnormal_exit", ""),
    ],
)
async def test_persistent_tailer_recovers_timeout_eof_5xx_and_abnormal_exit(
    persistent_native,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure_mode: str,
    error_text: str,
) -> None:
    native, spawn, processes = persistent_native
    normal_spawn = spawn.side_effect

    async def with_open_stderr(*args: Any, **kwargs: Any) -> _PersistentProcess:
        process = cast(_PersistentProcess, await normal_spawn(*args, **kwargs))
        process.stderr = _FakeStream()
        return process

    spawn.side_effect = with_open_stderr
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("Run diagnostics", [], client_turn_id=f"turn-{failure_mode}")
        _emit(processes[0], {"event": "init", "conversation_id": "conv-transient"})
        _emit(processes[0], _tool_step(1, "ACTIVE"))
        if failure_mode == "result_error":
            _emit(processes[0], _tool_step(1, "DONE", output="ok"))
            _emit(
                processes[0],
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "conv-transient",
                        "status": "ERROR",
                        "error": error_text,
                        "num_turns": 1,
                    },
                },
            )
        elif failure_mode == "mid_turn_eof":
            # Tool step 1 was left ACTIVE when the stream dropped; adapter must
            # close the open tool call as failed before emitting retrying STATUS.
            processes[0].stderr.push(f"{error_text}\n".encode())
            processes[0].stderr.push(b"")
            processes[0].returncode = 1
            processes[0].stdout.push(b"")
        else:
            _emit(processes[0], _tool_step(1, "DONE", output="ok"))
            processes[0].stderr.push(b"")
            processes[0].returncode = 2
            processes[0].stdout.push(b"")

        await _wait_until(lambda: len(processes) == 2 and len(processes[1].stdin.written) == 1)
        retry_args = list(spawn.call_args_list[1].args)
        assert retry_args[retry_args.index("--conversation") + 1] == "conv-transient"

        _emit(processes[1], {"event": "init", "conversation_id": "conv-transient"})
        _emit(
            processes[1],
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "Recovered answer.",
                },
            },
        )
        _emit(
            processes[1],
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-transient",
                    "status": "SUCCESS",
                    "response": "Recovered answer.",
                    "num_turns": 2,
                },
            },
        )

        events = await _through_completion(queue)
        assert [e for e in events if e.type == AgentStreamEventType.ERROR] == []
        status_events = [e for e in events if e.type == AgentStreamEventType.STATUS]
        assert len(status_events) == 1
        assert status_events[0].payload["provider_status"] == "retrying"
        assert status_events[0].payload["attempt"] == 1
        if failure_mode == "mid_turn_eof":
            tool_completed = [
                e for e in events if e.type == AgentStreamEventType.TOOL_CALL_COMPLETED
            ]
            assert len(tool_completed) == 1
            assert tool_completed[0].payload["status"] == "failed"
            assert tailer.active_tool_label is None
        completions = [e for e in events if e.type == AgentStreamEventType.TURN_COMPLETED]
        assert len(completions) == 1
        assert completions[0].payload["status"] == "completed"
        assert not tailer.hard_failed
    finally:
        await tailer.stop()


async def test_persistent_tailer_cold_start_retry_before_init_preserves_and_cleans_staged_images(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, spawn, processes = persistent_native
    native_module = importlib.import_module("claude_hub.services.agent_stream.native")
    image_dir = tmp_path / "cursor-images"
    image_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(native_module, "_cursor_image_temp_dir", lambda: image_dir)

    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    try:
        await tailer.send_message(
            "Inspect this screenshot", [_VALID_PNG], client_turn_id="cold-img-turn"
        )
        staged_files = list(image_dir.glob("agy-img-*.png"))
        assert len(staged_files) == 1
        assert staged_files[0].exists()
        first_prompt = json.loads(processes[0].stdin.written[0])["message"]["content"]
        assert str(staged_files[0]) in first_prompt
        assert "<claude_hub_instructions>" in first_prompt

        # Attempt 0 fails before init (no conversation_id yet).
        _emit(
            processes[0],
            {
                "event": "result",
                "result": {
                    "status": "ERROR",
                    "error": "UNAVAILABLE (code 503): Service Unavailable",
                },
            },
        )
        await _wait_until(lambda: len(processes) == 2 and len(processes[1].stdin.written) == 1)
        # Staged image must still exist on disk for the replayed prompt!
        assert staged_files[0].exists()
        assert "--conversation" not in spawn.call_args_list[1].args
        second_prompt = json.loads(processes[1].stdin.written[0])["message"]["content"]
        assert second_prompt == first_prompt

        # Retry 1 also fails before init with an abnormal process exit.
        processes[1].returncode = 1
        processes[1].stdout.push(b"")
        await _wait_until(lambda: len(processes) == 3 and len(processes[2].stdin.written) == 1)
        assert staged_files[0].exists()
        assert "--conversation" not in spawn.call_args_list[2].args
        third_prompt = json.loads(processes[2].stdin.written[0])["message"]["content"]
        assert third_prompt == first_prompt

        # Retry 2 succeeds.
        _emit(processes[2], {"event": "init", "conversation_id": "conv-cold-ok"})
        _emit(
            processes[2],
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-cold-ok",
                    "status": "SUCCESS",
                    "response": "Screenshot analyzed.",
                    "num_turns": 1,
                },
            },
        )
        events = await _through_completion(queue)
        status_events = [e for e in events if e.type == AgentStreamEventType.STATUS]
        assert [e.payload["attempt"] for e in status_events] == [1, 2]
        assert all(e.payload["resumed"] is False for e in status_events)
        completions = [e for e in events if e.type == AgentStreamEventType.TURN_COMPLETED]
        assert len(completions) == 1
        assert completions[0].payload["status"] == "completed"
        # Temp image file must be cleaned up once the turn completes.
        assert not staged_files[0].exists()
        assert list(image_dir.glob("agy-img-*")) == []
    finally:
        await tailer.stop()


async def test_persistent_tailer_exhausting_retry_limit_surfaces_real_error_and_single_completion(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, spawn, processes = persistent_native
    native_module = importlib.import_module("claude_hub.services.agent_stream.native")
    image_dir = tmp_path / "cursor-images"
    image_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(native_module, "_cursor_image_temp_dir", lambda: image_dir)

    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    err_404 = "NOT_FOUND (code 404): Requested entity was not found."
    try:
        await tailer.send_message("Analyze with image", [_VALID_PNG], client_turn_id="exhaust-turn")
        staged_files = list(image_dir.glob("agy-img-*.png"))
        assert len(staged_files) == 1

        for attempt_idx in range(3):
            await _wait_until(
                lambda idx=attempt_idx: (
                    len(processes) == idx + 1 and len(processes[idx].stdin.written) == 1
                )
            )
            assert staged_files[0].exists()
            _emit(
                processes[attempt_idx],
                {"event": "init", "conversation_id": "conv-exhaust"},
            )
            _emit(
                processes[attempt_idx],
                _step_usage(attempt_idx + 1, {"input_tokens": 100, "output_tokens": 10}),
            )
            _emit(
                processes[attempt_idx],
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "conv-exhaust",
                        "status": "ERROR",
                        "error": err_404,
                        "num_turns": attempt_idx + 1,
                    },
                },
            )
            processes[attempt_idx].returncode = 1
            processes[attempt_idx].stdout.push(b"")

        events = await _through_completion(queue)
        assert spawn.await_count == 3
        status_events = [e for e in events if e.type == AgentStreamEventType.STATUS]
        assert [e.payload["attempt"] for e in status_events] == [1, 2]
        error_events = [e for e in events if e.type == AgentStreamEventType.ERROR]
        assert len(error_events) == 1
        assert error_events[0].payload["message"] == err_404
        completions = [e for e in events if e.type == AgentStreamEventType.TURN_COMPLETED]
        assert len(completions) == 1
        assert completions[0].turn_id == "exhaust-turn"
        assert completions[0].payload["status"] == "failed"
        assert completions[0].payload["usage"]["input"] == 300
        assert completions[0].payload["usage"]["output"] == 30
        assert not staged_files[0].exists()
        assert not tailer.hard_failed
    finally:
        await tailer.stop()


@pytest.mark.parametrize(
    ("result_payload", "expected_error_substring"),
    [
        (
            {
                "status": "ERROR",
                "error": "Antigravity is not currently available in your location.",
            },
            "not currently available in your location",
        ),
        (
            {
                "status": "ERROR",
                "error": "UNAUTHENTICATED (code 401): Request had invalid authentication credentials.",
            },
            "UNAUTHENTICATED",
        ),
        (
            {
                "status": "ERROR",
                "error": "timed out after 10s, skipping keyring auth",
            },
            "skipping keyring auth",
        ),
        (
            {
                "status": "ERROR",
                "error": "RESOURCE_EXHAUSTED (code 429): Quota exceeded for quota metric",
            },
            "RESOURCE_EXHAUSTED",
        ),
        (
            {
                "status": "ERROR",
                "error": "INVALID_ARGUMENT (code 400): model gemini-invalid not found",
            },
            "INVALID_ARGUMENT",
        ),
        (
            {
                "status": "ERROR",
                "error": "NOT_FOUND (code 404): model gemini-nonexistent was not found",
            },
            "model gemini-nonexistent was not found",
        ),
        (
            {
                "status": "SUCCESS",
                "response": "",
                "denied_actions": [{"action": "command", "display_name": "RunCommand"}],
            },
            "Solo Mode",
        ),
    ],
)
async def test_persistent_tailer_non_retryable_errors_fail_immediately_without_retry(
    persistent_native,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    result_payload: dict[str, Any],
    expected_error_substring: str,
) -> None:
    native, spawn, processes = persistent_native
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("prompt", [], client_turn_id="non-retryable-turn")
        _emit(processes[0], {"event": "init", "conversation_id": "conv-nonretry"})
        _emit(processes[0], {"event": "result", "result": result_payload})
        processes[0].returncode = 1
        processes[0].stdout.push(b"")

        events = await _through_completion(queue)
        assert spawn.await_count == 1
        assert [e for e in events if e.type == AgentStreamEventType.STATUS] == []
        error_events = [e for e in events if e.type == AgentStreamEventType.ERROR]
        assert len(error_events) == 1
        assert expected_error_substring in error_events[0].payload["message"]
        completions = [e for e in events if e.type == AgentStreamEventType.TURN_COMPLETED]
        assert len(completions) == 1
        assert completions[0].payload["status"] == "failed"
    finally:
        await tailer.stop()


async def test_persistent_tailer_recovered_turn_result_error_completes_without_spurious_retry(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, spawn, processes = persistent_native
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("question", [], client_turn_id="already-recovered")
        _emit(processes[0], {"event": "init", "conversation_id": "conv-rec"})
        _emit(
            processes[0],
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "Substantive final answer already delivered by agy.",
                },
            },
        )
        _emit(
            processes[0],
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-rec",
                    "status": "ERROR",
                    "response": "Substantive final answer already delivered by agy.",
                    "error": (
                        "API error (attempt 1): request failed: Post "
                        '"https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF'
                    ),
                    "num_turns": 1,
                },
            },
        )

        events = await _through_completion(queue)
        assert spawn.await_count == 1
        assert [e for e in events if e.type == AgentStreamEventType.STATUS] == []
        assert [e for e in events if e.type == AgentStreamEventType.ERROR] == []
        completions = [e for e in events if e.type == AgentStreamEventType.TURN_COMPLETED]
        assert len(completions) == 1
        assert completions[0].payload["status"] == "completed"
    finally:
        await tailer.stop()


async def test_persistent_tailer_cancel_and_stop_interrupt_in_flight_retry_backoff_cleanly(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, spawn, processes = persistent_native
    native_module = importlib.import_module("claude_hub.services.agent_stream.native")
    image_dir = tmp_path / "cursor-images"
    image_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(native_module, "_cursor_image_temp_dir", lambda: image_dir)
    # Use a long backoff so cancellation must actively abort the sleep rather
    # than waiting for it to expire.
    native._turn_recovery_retry_delays = (10.0, 20.0)

    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    try:
        await tailer.send_message(
            "Long retry turn", [_VALID_PNG], client_turn_id="cancel-during-backoff"
        )
        staged_files = list(image_dir.glob("agy-img-*.png"))
        assert len(staged_files) == 1

        _emit(processes[0], {"event": "init", "conversation_id": "conv-cancel-retry"})
        _emit(processes[0], _tool_step(1, "ACTIVE"))
        _emit(processes[0], _tool_step(1, "DONE", output="ok"))
        _emit(
            processes[0],
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-cancel-retry",
                    "status": "ERROR",
                    "error": "NOT_FOUND (code 404): Requested entity was not found.",
                    "num_turns": 1,
                },
            },
        )

        # Wait until the retrying STATUS event arrives and recovery is sleeping in backoff.
        await _wait_until(
            lambda: (
                native._turn_recovery_task is not None and not native._turn_recovery_task.done()
            )
        )
        assert await asyncio.wait_for(tailer.cancel_turn(), timeout=1.0)
        events = await _through_completion(queue)
        assert events[-1].turn_id == "cancel-during-backoff"
        assert events[-1].payload["status"] == "cancelled"

        await asyncio.wait_for(tailer._await_turn_teardown(), timeout=1.0)
        assert native._turn_recovery_task is None
        assert not native.turn_in_flight
        assert not staged_files[0].exists()

        # Subsequent turn on the same session resumes the conversation cleanly.
        native._turn_recovery_retry_delays = (0.01, 0.02)
        await tailer.send_message("Follow-up turn", [], client_turn_id="after-cancel")
        latest_proc = processes[-1]
        _emit(latest_proc, {"event": "init", "conversation_id": "conv-cancel-retry"})
        _emit(
            latest_proc,
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-cancel-retry",
                    "status": "SUCCESS",
                    "response": "Done.",
                    "num_turns": 2,
                },
            },
        )
        followup_events = await _through_completion(queue)
        assert followup_events[-1].turn_id == "after-cancel"
        assert followup_events[-1].payload["status"] == "completed"

        all_persisted = (await tailer.store.read_since()).events
        all_completions = [
            e for e in all_persisted if e.type == AgentStreamEventType.TURN_COMPLETED
        ]
        assert [(e.turn_id, e.payload["status"]) for e in all_completions] == [
            ("cancel-during-backoff", "cancelled"),
            ("after-cancel", "completed"),
        ]
    finally:
        await tailer.stop()


async def test_persistent_tailer_stop_and_steer_during_retry_backoff_clean_up_without_leaks(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, spawn, processes = persistent_native
    native_module = importlib.import_module("claude_hub.services.agent_stream.native")
    image_dir = tmp_path / "cursor-images"
    image_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(native_module, "_cursor_image_temp_dir", lambda: image_dir)
    native._turn_recovery_retry_delays = (10.0, 20.0)

    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("Initial turn", [_VALID_PNG], client_turn_id="pre-steer-turn")
        staged_files = list(image_dir.glob("agy-img-*.png"))
        assert len(staged_files) == 1

        _emit(processes[0], {"event": "init", "conversation_id": "conv-steer-retry"})
        _emit(processes[0], _tool_step(1, "ACTIVE"))
        _emit(
            processes[0],
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-steer-retry",
                    "status": "ERROR",
                    "error": "DEADLINE_EXCEEDED: context deadline exceeded",
                    "num_turns": 1,
                },
            },
        )
        await _wait_until(
            lambda: (
                native._turn_recovery_task is not None and not native._turn_recovery_task.done()
            )
        )
        # Closing the interrupted tool must preserve the announced backoff.
        while True:
            event = await asyncio.wait_for(queue.get(), timeout=2)
            if event.payload.get("provider_status") == "retrying":
                break
        assert "main" in tailer._provider_retry_until

        # Fallback steer cancels the in-flight retry backoff and sends the steered turn.
        native._turn_recovery_retry_delays = (0.01, 0.02)
        await asyncio.wait_for(
            tailer.send_message(
                "Steered replacement",
                [],
                client_turn_id="steered-turn",
                delivery="steer",
            ),
            timeout=1.5,
        )
        assert not staged_files[0].exists()
        first_batch = await _through_completion(queue)
        assert first_batch[-1].turn_id == "pre-steer-turn"
        assert first_batch[-1].payload["status"] == "cancelled"

        latest_proc = processes[-1]
        _emit(latest_proc, {"event": "init", "conversation_id": "conv-steer-retry"})
        _emit(
            latest_proc,
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 3,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "Steered reply.",
                },
            },
        )
        _emit(
            latest_proc,
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-steer-retry",
                    "status": "SUCCESS",
                    "response": "Steered reply.",
                    "num_turns": 2,
                },
            },
        )
        second_batch = await _through_completion(queue)
        assert second_batch[-1].turn_id == "steered-turn"
        assert second_batch[-1].payload["status"] == "completed"
        assert "main" not in tailer._provider_retry_until
    finally:
        await tailer.stop()


async def test_persistent_tailer_exhausting_retries_on_eof_preserves_prior_error_and_usage(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native, spawn, processes = persistent_native
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    await tailer.subscribe()
    try:
        await tailer.send_message("Work", [], client_turn_id="eof-exhaust-turn")
        # Attempt 0: fails with 404 result.
        _emit(processes[0], {"event": "init", "conversation_id": "conv-eof-ex"})
        _emit(processes[0], _step_usage(1, {"input_tokens": 50, "output_tokens": 5}))
        _emit(
            processes[0],
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-eof-ex",
                    "status": "ERROR",
                    "error": "NOT_FOUND (code 404): Requested entity was not found.",
                    "num_turns": 1,
                },
            },
        )
        await _wait_until(lambda: len(processes) == 2 and len(processes[1].stdin.written) == 1)

        # Retry 1: fails with 503 result.
        _emit(processes[1], {"event": "init", "conversation_id": "conv-eof-ex"})
        _emit(processes[1], _step_usage(2, {"input_tokens": 60, "output_tokens": 6}))
        _emit(
            processes[1],
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-eof-ex",
                    "status": "ERROR",
                    "error": "UNAVAILABLE (code 503): Service Unavailable",
                    "num_turns": 2,
                },
            },
        )
        await _wait_until(lambda: len(processes) == 3 and len(processes[2].stdin.written) == 1)

        # Retry 2: crashes with EOF after emitting init + step usage.
        _emit(processes[2], {"event": "init", "conversation_id": "conv-eof-ex"})
        _emit(processes[2], _step_usage(3, {"input_tokens": 70, "output_tokens": 7}))
        processes[2].returncode = 1
        processes[2].stdout.push(b"")

        assert tailer._task is not None
        await asyncio.wait_for(tailer._task, 2)
        assert spawn.await_count == 3
        events = (await tailer.store.read_since()).events
        status_events = [e for e in events if e.type == AgentStreamEventType.STATUS]
        assert [e.payload["attempt"] for e in status_events] == [1, 2]
        errors = [e for e in events if e.type == AgentStreamEventType.ERROR]
        completions = [e for e in events if e.type == AgentStreamEventType.TURN_COMPLETED]
        assert len(errors) == len(completions) == 1
        assert "provider exited with code 1" in errors[0].payload["message"]
        assert "UNAVAILABLE (code 503)" in errors[0].payload["message"]
        assert completions[0].payload["status"] == "failed"
        assert completions[0].payload["usage"]["input"] == 180
        assert completions[0].payload["usage"]["output"] == 18
    finally:
        await tailer.stop()


async def test_persistent_tailer_cancel_teardown_race_drops_inflight_retry_status_and_clears_retry_wait(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Reproduce the race between tailer.cancel_turn() (which persists
    # TURN_COMPLETED(status="cancelled"), clears _active_turn_id=None and
    # _provider_retry_until, and schedules background _run_turn_teardown) and
    # an already-queued synthetic retry_status record consumed before
    # transport.cancel_active_turn() sets _client_requested_stop=True.
    native, spawn, processes = persistent_native
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    teardown_proceed = asyncio.Event()
    real_cancel = native.cancel_active_turn

    async def delayed_cancel_active_turn() -> None:
        await teardown_proceed.wait()
        await real_cancel()

    monkeypatch.setattr(native, "cancel_active_turn", delayed_cancel_active_turn)
    try:
        await tailer.send_message("Race turn", [], client_turn_id="race-cancel-turn")
        _emit(processes[0], {"event": "init", "conversation_id": "conv-race-cancel"})
        _emit(processes[0], _tool_step(1, "ACTIVE"))
        _emit(processes[0], _tool_step(1, "DONE", output="ok"))
        while True:
            ev = await asyncio.wait_for(queue.get(), timeout=2.0)
            if ev.type == AgentStreamEventType.TOOL_CALL_COMPLETED:
                break

        # Cancel the turn while holding transport.cancel_active_turn() in background teardown.
        assert await tailer.cancel_turn()
        cancelled_events = await _through_completion(queue)
        assert cancelled_events[-1].turn_id == "race-cancel-turn"
        assert cancelled_events[-1].payload["status"] == "cancelled"
        assert tailer._active_turn_id is None
        assert tailer._turn_completed_seen is True
        assert tailer._turn_teardown_pending is True
        assert native._client_requested_stop is False

        # Enqueue a synthetic retry_status record on the current stdout generation
        # before cancel_active_turn() runs.
        retry_record = {
            "event": "retry_status",
            "retry": {
                "attempt": 1,
                "max_attempts": 2,
                "delay_seconds": 30.0,
                "error": "NOT_FOUND (code 404): Requested entity was not found.",
                "resumed": True,
                "continuation": True,
            },
        }
        assert tailer._note_raw_provider_wait(retry_record) is False
        assert "main" not in tailer._provider_retry_until

        late_subagent = {
            "event": "step_update",
            "step_update": {
                "step_index": 3,
                "state": "DONE",
                "step_type": "subagent",
                "tool_name": "invoke_subagent",
                "subagent_info": {"subagents": [{"conversation_id": "cancelled-child"}]},
            },
        }
        await native._stdout_queue.put((native._stdout_generation, late_subagent))
        await native._stdout_queue.put((native._stdout_generation, retry_record))
        await _wait_until(lambda: native._stdout_queue.empty())
        await asyncio.sleep(0.05)

        # No unattributed STATUS(turn_id=None) may be persisted after TURN_COMPLETED,
        # and _provider_retry_until["main"] must remain empty.
        persisted = (await tailer.store.read_since()).events
        assert [e for e in persisted if e.type == AgentStreamEventType.STATUS] == []
        assert persisted[-1].type == AgentStreamEventType.TURN_COMPLETED
        assert persisted[-1].payload["status"] == "cancelled"
        assert "main" not in tailer._provider_retry_until

        assert not tailer._active_subagent_threads
        teardown_proceed.set()
        await asyncio.wait_for(tailer._await_turn_teardown(), timeout=1.0)
    finally:
        teardown_proceed.set()
        await tailer.stop()


def test_adapter_normalizes_subagent_step_and_manage_subagents_lifecycle() -> None:
    adapter = AntigravityEventAdapter()
    ctx = _ctx(turn_id="turn-sub-norm")
    sub_id = "da558742-f93e-4f18-80f6-a2477f74de82"

    started = adapter.normalize_line(
        {
            "event": "step_update",
            "step_update": {
                "step_index": 306,
                "state": "ACTIVE",
                "step_type": "subagent",
                "tool_name": "invoke_subagent",
                "subagent_info": {
                    "subagents": [
                        {
                            "type_name": "self",
                            "role": "Blind MR Reviewer",
                            "initial_prompt": "Perform a blind review.",
                        }
                    ]
                },
            },
        },
        ctx,
    )
    assert len(started) == 1
    assert started[0].type == AgentStreamEventType.TOOL_CALL_STARTED
    assert started[0].payload["name"] == "invoke_subagent"
    assert started[0].payload["args"]["role"] == "Blind MR Reviewer"

    completed = adapter.normalize_line(
        {
            "event": "step_update",
            "step_update": {
                "step_index": 306,
                "state": "DONE",
                "step_type": "subagent",
                "tool_name": "invoke_subagent",
                "subagent_info": {
                    "subagents": [
                        {
                            "type_name": "self",
                            "role": "Blind MR Reviewer",
                            "initial_prompt": "Perform a blind review.",
                            "conversation_id": sub_id,
                            "log_uri": f"file:///tmp/{sub_id}/transcript.jsonl",
                        }
                    ]
                },
            },
        },
        ctx,
    )
    assert [e.type for e in completed] == [
        AgentStreamEventType.TOOL_CALL_COMPLETED,
        AgentStreamEventType.STATUS,
    ]
    assert completed[0].payload["status"] == "completed"
    assert sub_id in completed[0].payload["result"]
    assert completed[1].payload["provider_status"] == "subagent_lifecycle"
    assert completed[1].payload["subagent_status"] == "active"
    assert completed[1].payload["subagent_thread"] == sub_id
    assert completed[1].payload["subagent_name"] == "Blind MR Reviewer"

    # Killing the subagent via manage_subagents transitions lifecycle to cancelled.
    killed = adapter.normalize_line(
        {
            "event": "step_update",
            "step_update": {
                "step_index": 351,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "manage_subagents",
                "tool_info": {
                    "name": "manage_subagents",
                    "parameters": {
                        "Action": '"kill"',
                        "ConversationIds": [f'"{sub_id}"'],
                    },
                    "output": f"Successfully killed 1 subagent(s): [{sub_id}]",
                },
            },
        },
        ctx,
    )
    assert [e.type for e in killed] == [
        AgentStreamEventType.TOOL_CALL_COMPLETED,
        AgentStreamEventType.STATUS,
    ]
    assert killed[1].payload["provider_status"] == "subagent_lifecycle"
    assert killed[1].payload["subagent_status"] == "cancelled"
    assert killed[1].payload["subagent_thread"] == sub_id

    # Reviving via send_message re-activates the subagent lifecycle, and result closes it.
    revived = adapter.normalize_line(
        {
            "event": "step_update",
            "step_update": {
                "step_index": 352,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "send_message",
                "tool_info": {
                    "name": "send_message",
                    "parameters": {"Recipient": f'"{sub_id}"', "Message": '"Continue"'},
                    "output": f'Message sent to "{sub_id}".',
                },
            },
        },
        ctx,
    )
    assert [e.type for e in revived] == [
        AgentStreamEventType.TOOL_CALL_COMPLETED,
        AgentStreamEventType.STATUS,
    ]
    assert revived[1].payload["subagent_status"] == "active"
    assert revived[1].payload["subagent_thread"] == sub_id

    final = adapter.normalize_line(
        {
            "event": "result",
            "result": {"status": "SUCCESS", "response": "All done."},
        },
        ctx,
    )
    lifecycle_events = [
        e
        for e in final
        if e.type == AgentStreamEventType.STATUS
        and e.payload.get("provider_status") == "subagent_lifecycle"
    ]
    assert len(lifecycle_events) == 1
    assert lifecycle_events[0].payload["subagent_status"] == "completed"
    assert lifecycle_events[0].payload["subagent_thread"] == sub_id
    assert final[-1].type == AgentStreamEventType.TURN_COMPLETED
    assert final[-1].payload["status"] == "completed"


async def test_persistent_tailer_suppresses_inactivity_watchdog_while_waiting_on_native_subagent(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduce session 3152cd69-1aeb-4d3b-ae91-116801ec4c61: dispatching a
    native invoke_subagent completes its spawn step immediately, emits an
    acknowledgement text_delta, and then waits silently (>600s) while the child
    subagent runs. The inactivity watchdog must NOT reap the turn."""
    tailer_module = importlib.import_module("claude_hub.services.agent_stream.tailer")
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.015)
    monkeypatch.setattr(tailer_module, "STREAM_INACTIVITY_TIMEOUT_S", 0.0)
    monkeypatch.setattr(tailer_module, "_MIN_TURN_SILENCE_S", 0.02)

    native, spawn, processes = persistent_native
    normal_spawn = spawn.side_effect

    async def with_open_stderr(*args: Any, **kwargs: Any) -> _PersistentProcess:
        process = cast(_PersistentProcess, await normal_spawn(*args, **kwargs))
        process.stderr = _FakeStream()
        return process

    spawn.side_effect = with_open_stderr
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    conv_id = "e8cd8c0c-327e-456e-abf1-7537daa81c3c"
    sub_id = "da558742-f93e-4f18-80f6-a2477f74de82"
    child_transcript = tmp_path / "child_transcript.jsonl"
    child_transcript.write_text('{"step_index":0,"status":"DONE"}\n', encoding="utf-8")

    try:
        await tailer.send_message(
            "找个subagent黑盒盲审一下这个mr 不要给他太多context",
            [],
            client_turn_id="turn-subagent-wait",
        )
        _emit(processes[0], {"event": "init", "conversation_id": conv_id})
        _emit(
            processes[0],
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": conv_id,
                    "step_index": 306,
                    "state": "ACTIVE",
                    "step_type": "subagent",
                    "tool_name": "invoke_subagent",
                    "subagent_info": {
                        "subagents": [
                            {
                                "type_name": "self",
                                "role": "Blind MR Reviewer",
                                "initial_prompt": "Perform blind review.",
                            }
                        ]
                    },
                },
            },
        )
        _emit(
            processes[0],
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": conv_id,
                    "step_index": 306,
                    "state": "DONE",
                    "step_type": "subagent",
                    "tool_name": "invoke_subagent",
                    "subagent_info": {
                        "subagents": [
                            {
                                "type_name": "self",
                                "role": "Blind MR Reviewer",
                                "initial_prompt": "Perform blind review.",
                                "conversation_id": sub_id,
                                "log_uri": f"file://{child_transcript}",
                            }
                        ]
                    },
                },
            },
        )
        _emit(
            processes[0],
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": conv_id,
                    "step_index": 307,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "已派发独立的只读盲审 Subagent，等它回报结果后我会直接汇总给你。\n",
                },
            },
        )
        processes[0].stderr.push(b"root agent idle; waiting up to 30m0s for 1 background task(s)\n")

        await _wait_until(lambda: sub_id in tailer._active_subagent_threads)
        assert tailer._active_tool_call_ids == set()
        assert native.has_pending_background_work() is True
        assert tailer._waiting_for_external_activity() is True

        # Simulate 15 minutes (>600s) of parent stdout silence while the child runs.
        stale_stamp = time.monotonic() - 900.0
        tailer._last_event_at = stale_stamp
        child_transcript.write_text(
            '{"step_index":0,"status":"DONE"}\n{"step_index":50,"status":"DONE"}\n',
            encoding="utf-8",
        )
        assert tailer._stream_inactive() is False
        assert tailer._last_event_at > stale_stamp

        await asyncio.sleep(0.08)
        assert len(processes) == 1
        assert native.turn_in_flight is True
        assert not tailer.hard_failed

        # Child subagent finishes and wakes parent to deliver the final summary.
        _emit(
            processes[0],
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": conv_id,
                    "step_index": 318,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "盲审 Subagent 已完成审查，未发现 P0/P1 阻塞缺陷。",
                },
            },
        )
        _emit(
            processes[0],
            {
                "event": "result",
                "result": {
                    "conversation_id": conv_id,
                    "status": "SUCCESS",
                    "response": "盲审 Subagent 已完成审查，未发现 P0/P1 阻塞缺陷。",
                    "num_turns": 1,
                },
            },
        )

        events = await _through_completion(queue)
        assert [e for e in events if e.type == AgentStreamEventType.ERROR] == []
        lifecycle_statuses = [
            e.payload.get("subagent_status")
            for e in events
            if e.type == AgentStreamEventType.STATUS
            and e.payload.get("provider_status") == "subagent_lifecycle"
        ]
        assert lifecycle_statuses == ["active", "completed"]
        assert tailer._active_subagent_threads == set()
        assert native.has_pending_background_work() is False
        assert events[-1].type == AgentStreamEventType.TURN_COMPLETED
        assert events[-1].payload["status"] == "completed"
    finally:
        await tailer.stop()


async def test_persistent_tailer_stderr_background_task_wait_notice_suppresses_inactivity_watchdog(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When agy prints 'root agent idle; waiting ... for N background task(s)' on
    stderr (e.g. for a scheduled timer or background command), has_pending_background_work
    suppresses STREAM_INACTIVITY_TIMEOUT_S until agy resumes."""
    tailer_module = importlib.import_module("claude_hub.services.agent_stream.tailer")
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.015)
    monkeypatch.setattr(tailer_module, "STREAM_INACTIVITY_TIMEOUT_S", 0.0)
    monkeypatch.setattr(tailer_module, "_MIN_TURN_SILENCE_S", 0.02)

    native, spawn, processes = persistent_native
    normal_spawn = spawn.side_effect

    async def with_open_stderr(*args: Any, **kwargs: Any) -> _PersistentProcess:
        process = cast(_PersistentProcess, await normal_spawn(*args, **kwargs))
        process.stderr = _FakeStream()
        return process

    spawn.side_effect = with_open_stderr
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("Wait on background job", [], client_turn_id="turn-bg-stderr")
        _emit(processes[0], {"event": "init", "conversation_id": "conv-bg-stderr"})
        processes[0].stderr.push(b"root agent idle; ")
        processes[0].stderr.push(b"waiting\n")
        await _wait_until(lambda: native.has_pending_background_work() is True)
        assert tailer._waiting_for_external_activity() is True

        tailer._last_event_at = time.monotonic() - 1200.0
        assert tailer._stream_inactive() is False
        await asyncio.sleep(0.08)
        assert len(processes) == 1
        assert native.turn_in_flight is True

        _emit(
            processes[0],
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "Background job finished.",
                },
            },
        )
        _emit(
            processes[0],
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-bg-stderr",
                    "status": "SUCCESS",
                    "response": "Background job finished.",
                    "num_turns": 1,
                },
            },
        )
        events = await _through_completion(queue)
        assert [e for e in events if e.type == AgentStreamEventType.ERROR] == []
        assert events[-1].payload["status"] == "completed"
        processes[0].stderr.push(b"old authentication warning\n")
        await _wait_until(lambda: b"authentication warning" in native._stderr_buffer)
        assert not native._waiting_for_background_tasks

        await tailer.send_message("Next request", [], client_turn_id="after-bg-stderr")
        assert len(processes) == 1
        assert native._stderr_buffer == b""
        assert native._exit_error is None
    finally:
        await tailer.stop()


async def test_persistent_tailer_recovers_genuinely_silent_stream_with_continuation_then_reaps_after_max_retries(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When agy genuinely stalls mid-turn with no active tools or subagents,
    STREAM_INACTIVITY_TIMEOUT_S triggers bounded in-turn recovery (--conversation
    continuation) before falling back to 'Turn stopped after the stream went silent.'."""
    tailer_module = importlib.import_module("claude_hub.services.agent_stream.tailer")
    monkeypatch.setattr(tailer_module, "POLL_INTERVAL_S", 0.015)
    monkeypatch.setattr(tailer_module, "STREAM_INACTIVITY_TIMEOUT_S", 0.04)
    monkeypatch.setattr(tailer_module, "_MIN_TURN_SILENCE_S", 0.02)

    native, spawn, processes = persistent_native
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    conv_id = "conv-silent-recover"

    try:
        # 1) Turn 1: stalls after a completed tool step -> recovers in-place and completes!
        await tailer.send_message("Analyze silent stream", [], client_turn_id="turn-silent-ok")
        _emit(processes[0], {"event": "init", "conversation_id": conv_id})
        _emit(processes[0], _tool_step(1, "ACTIVE"))
        _emit(processes[0], _tool_step(1, "DONE", output="step 1 done"))
        while True:
            ev = await asyncio.wait_for(queue.get(), timeout=2.0)
            if ev.type == AgentStreamEventType.TOOL_CALL_COMPLETED:
                break

        # Force inactivity expiry with no active tools or subagents.
        tailer._last_event_at = time.monotonic() - 600.0
        await _wait_until(lambda: len(processes) == 2 and len(processes[1].stdin.written) == 1)

        retry_args = list(spawn.call_args_list[1].args)
        assert "--conversation" in retry_args
        assert retry_args[retry_args.index("--conversation") + 1] == conv_id
        continuation_msg = json.loads(processes[1].stdin.written[0])["message"]["content"]
        assert continuation_msg == antigravity_module._RECOVERY_CONTINUE_PROMPT

        _emit(processes[1], {"event": "init", "conversation_id": conv_id})
        _emit(
            processes[1],
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "Recovered after silent stream stall.",
                },
            },
        )
        _emit(
            processes[1],
            {
                "event": "result",
                "result": {
                    "conversation_id": conv_id,
                    "status": "SUCCESS",
                    "response": "Recovered after silent stream stall.",
                    "num_turns": 2,
                },
            },
        )

        events_turn1 = await _through_completion(queue)
        assert [e for e in events_turn1 if e.type == AgentStreamEventType.ERROR] == []
        retry_statuses = [
            e
            for e in events_turn1
            if e.type == AgentStreamEventType.STATUS
            and e.payload.get("provider_status") == "retrying"
        ]
        assert len(retry_statuses) == 1
        assert retry_statuses[0].payload["attempt"] == 1
        assert retry_statuses[0].payload["resumed"] is True
        assert retry_statuses[0].payload["continuation"] is True
        assert "stream idle timeout" in retry_statuses[0].payload["text"]
        assert events_turn1[-1].payload["status"] == "completed"

        # 2) Turn 2: stalls on initial attempt AND both retries -> reaps after 2 retries.
        await tailer.send_message("Stall forever", [], client_turn_id="turn-silent-exhaust")
        _emit(processes[1], {"event": "init", "conversation_id": conv_id})
        _emit(processes[1], _tool_step(3, "ACTIVE"))
        _emit(processes[1], _tool_step(3, "DONE", output="step 3 done"))
        while True:
            ev = await asyncio.wait_for(queue.get(), timeout=2.0)
            if ev.type == AgentStreamEventType.TOOL_CALL_COMPLETED:
                break

        # Attempt 0 goes silent -> triggers retry 1/2 (processes[2])
        tailer._last_event_at = time.monotonic() - 600.0
        await _wait_until(lambda: len(processes) == 3 and len(processes[2].stdin.written) == 1)

        # Retry 1/2 goes silent -> triggers retry 2/2 (processes[3])
        tailer._last_event_at = time.monotonic() - 600.0
        await _wait_until(lambda: len(processes) == 4 and len(processes[3].stdin.written) == 1)

        # Retry 2/2 also goes silent -> retries exhausted -> reaps with inactivity error!
        tailer._last_event_at = time.monotonic() - 600.0
        events_turn2 = await _through_completion(queue)
        retry_statuses_2 = [
            e
            for e in events_turn2
            if e.type == AgentStreamEventType.STATUS
            and e.payload.get("provider_status") == "retrying"
        ]
        assert [e.payload["attempt"] for e in retry_statuses_2] == [1, 2]
        errors_2 = [e for e in events_turn2 if e.type == AgentStreamEventType.ERROR]
        assert len(errors_2) == 1
        assert "Turn stopped after the stream went silent." in errors_2[0].payload["message"]
        assert events_turn2[-1].type == AgentStreamEventType.TURN_COMPLETED
        assert events_turn2[-1].payload["status"] == "cancelled"
    finally:
        await tailer.stop()


async def test_persistent_tailer_hub_subagents_suppress_inactivity_and_cancel_fences_generation(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Running Hub background subagents (claude-hub agent run --background) suppress
    STREAM_INACTIVITY_TIMEOUT_S during an active Antigravity turn, and
    cancel_active_turn() immediately advances _min_valid_stdout_generation = _stdout_generation
    before awaiting _cancel_turn_recovery()."""
    subagent_notify = importlib.import_module("claude_hub.services.subagent_parent_notify")
    running_tabs = {"tab-hub-bg"}
    monkeypatch.setattr(
        subagent_notify, "has_running_hub_subagents", lambda tab_id: tab_id in running_tabs
    )

    native, _spawn, processes = persistent_native
    native.session.tab_id = "tab-hub-bg"
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("Run Hub subagent", [], client_turn_id="turn-hub-bg")
        _emit(processes[0], {"event": "init", "conversation_id": "conv-hub-bg"})
        while True:
            ev = await asyncio.wait_for(queue.get(), timeout=2.0)
            if ev.type == AgentStreamEventType.TURN_STARTED:
                break

        assert native.has_pending_background_work() is True
        assert tailer._waiting_for_external_activity() is True
        tailer._last_event_at = time.monotonic() - 1200.0
        assert tailer._stream_inactive() is False

        running_tabs.clear()
        assert native.has_pending_background_work() is False
        assert tailer._waiting_for_external_activity() is False

        # Simulate an in-flight recovery where _stdout_generation advanced ahead
        # of _min_valid_stdout_generation, and verify cancel_active_turn() fences
        # _min_valid_stdout_generation BEFORE awaiting _cancel_turn_recovery().
        native._stdout_generation = 5
        native._min_valid_stdout_generation = 0
        observed_min_gen_during_cancel: list[int] = []
        orig_cancel_recovery = native._cancel_turn_recovery

        async def _spy_cancel_recovery() -> None:
            observed_min_gen_during_cancel.append(native._min_valid_stdout_generation)
            await orig_cancel_recovery()

        monkeypatch.setattr(native, "_cancel_turn_recovery", _spy_cancel_recovery)
        await native.cancel_active_turn()
        assert observed_min_gen_during_cancel[0] == 5
        assert native._min_valid_stdout_generation >= 5
    finally:
        await tailer.stop()


# --- Account-verification challenge (intermittent HTTP 403) recovery ---


@pytest.mark.parametrize(
    "error_text",
    [
        # The bare result.error agy maps from AuthResult_VerificationRequired.
        "Verification Required",
        # The detailed upstream transport form (also seen on agy stderr).
        (
            "agent executor error: generating and executing: transport error "
            "(PermissionDenied, HTTP 403): Verify your account to continue.: "
            "PERMISSION_DENIED (code 403): Verify your account to continue."
        ),
        "Verification required. Please complete verification in your browser to continue.",
        "Please verify your account in your browser to continue",
    ],
)
def test_antigravity_verification_challenge_is_retryable(error_text: str) -> None:
    from claude_hub.services.agent_stream.antigravity_events import (
        _has_non_retryable_antigravity_error,
        _is_account_verification_challenge,
        _is_retryable_antigravity_error,
    )

    assert _is_account_verification_challenge(error_text) is True
    # The verify wording must win over the generic 403/PERMISSION_DENIED
    # fatal markers so bounded in-turn recovery can run.
    assert _has_non_retryable_antigravity_error(error_text) is False
    assert _is_retryable_antigravity_error(error_text) is True


@pytest.mark.parametrize(
    "error_text",
    [
        "PERMISSION_DENIED (code 403): caller does not have permission",
        "forbidden: this account is banned",
        "UNAUTHENTICATED (code 401): Request had invalid authentication credentials.",
        "RESOURCE_EXHAUSTED (code 429): Quota exceeded for quota metric",
    ],
)
def test_antigravity_non_verification_403_stays_non_retryable(error_text: str) -> None:
    from claude_hub.services.agent_stream.antigravity_events import (
        _is_account_verification_challenge,
        _is_retryable_antigravity_error,
    )

    assert _is_account_verification_challenge(error_text) is False
    assert _is_retryable_antigravity_error(error_text) is False


async def test_persistent_tailer_recovers_mid_turn_verification_required_with_continuation(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Reproduce the production failure (stream id 3113, seq 1043): after several
    # tool steps agy receives the intermittent upstream 403 verify-account
    # challenge, emits result(status="ERROR", error="Verification Required")
    # and exits without any in-process retry. Hub must intercept it as a
    # transient failure, rotate the process, resume with --conversation and the
    # continuation prompt (completed tools are not re-run), and complete.
    native, spawn, processes = persistent_native
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    conv_id = "verify-conv-70ec2ae4"
    try:
        await tailer.send_message("Run the deployment checks", [], client_turn_id="verify-turn")
        _emit(processes[0], {"event": "init", "conversation_id": conv_id})
        _emit(processes[0], _tool_step(20, "ACTIVE"))
        _emit(processes[0], _tool_step(20, "DONE", output="schedule list output"))
        _emit(processes[0], _tool_step(22, "ACTIVE"))
        _emit(
            processes[0],
            {
                **_tool_step(22, "DONE", output="arena get output"),
                "step_update": {
                    **_tool_step(22, "DONE", output="arena get output")["step_update"],
                    "usage": {
                        "input_tokens": 120000,
                        "cache_read_tokens": 100000,
                        "output_tokens": 2700,
                        "thinking_tokens": 1400,
                        "total_tokens": 25000,
                    },
                },
            },
        )
        _emit(
            processes[0],
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 23,
                    "state": "ERROR",
                    "step_type": "error_message",
                    "error": "Verification Required",
                },
            },
        )
        _emit(
            processes[0],
            {
                "event": "result",
                "result": {
                    "conversation_id": conv_id,
                    "status": "ERROR",
                    "finished_reason": "error",
                    "response": "",
                    "error": "Verification Required",
                    "num_turns": 1,
                },
            },
        )
        processes[0].returncode = 1
        processes[0].stdout.push(b"")

        await _wait_until(lambda: len(processes) == 2 and len(processes[1].stdin.written) == 1)
        assert spawn.await_count == 2
        retry_args = list(spawn.call_args_list[1].args)
        assert "--conversation" in retry_args
        assert retry_args[retry_args.index("--conversation") + 1] == conv_id
        continuation_msg = json.loads(processes[1].stdin.written[0])["message"]["content"]
        assert continuation_msg == antigravity_module._RECOVERY_CONTINUE_PROMPT
        assert "Run the deployment checks" not in continuation_msg

        _emit(processes[1], {"event": "init", "conversation_id": conv_id})
        _emit(
            processes[1],
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 24,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "Deployment checks completed after the verification retry.",
                    "usage": {
                        "input_tokens": 9000,
                        "cache_read_tokens": 80000,
                        "output_tokens": 400,
                        "thinking_tokens": 150,
                        "total_tokens": 9400,
                    },
                },
            },
        )
        _emit(
            processes[1],
            {
                "event": "result",
                "result": {
                    "conversation_id": conv_id,
                    "status": "SUCCESS",
                    "response": "Deployment checks completed after the verification retry.",
                    "num_turns": 2,
                },
            },
        )

        events = await _through_completion(queue)
        assert [e for e in events if e.type == AgentStreamEventType.ERROR] == []
        status_events = [e for e in events if e.type == AgentStreamEventType.STATUS]
        assert len(status_events) == 1
        assert status_events[0].payload["provider_status"] == "retrying"
        assert status_events[0].payload["attempt"] == 1
        assert status_events[0].payload["resumed"] is True
        assert status_events[0].payload["continuation"] is True
        assert "Verification Required" in status_events[0].payload["text"]

        completions = [e for e in events if e.type == AgentStreamEventType.TURN_COMPLETED]
        assert len(completions) == 1
        assert completions[0].turn_id == "verify-turn"
        assert completions[0].payload["status"] == "completed"
        assert not tailer.hard_failed
    finally:
        await tailer.stop()


async def test_persistent_tailer_verification_retry_exhausted_surfaces_actionable_guidance(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # When the verify-account challenge persists across every bounded retry,
    # the turn must fail with actionable guidance rather than the opaque bare
    # "Verification Required" string, and still emit exactly one completion.
    native, spawn, processes = persistent_native
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    verification_error = "Verification Required"
    try:
        await tailer.send_message("check status", [], client_turn_id="verify-exhaust")
        for attempt_idx in range(3):
            await _wait_until(
                lambda idx=attempt_idx: (
                    len(processes) == idx + 1 and len(processes[idx].stdin.written) == 1
                )
            )
            _emit(
                processes[attempt_idx],
                {"event": "init", "conversation_id": "conv-verify-exhaust"},
            )
            _emit(
                processes[attempt_idx],
                _step_usage(attempt_idx + 1, {"input_tokens": 100, "output_tokens": 10}),
            )
            _emit(
                processes[attempt_idx],
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "conv-verify-exhaust",
                        "status": "ERROR",
                        "error": verification_error,
                        "num_turns": attempt_idx + 1,
                    },
                },
            )
            processes[attempt_idx].returncode = 1
            processes[attempt_idx].stdout.push(b"")

        events = await _through_completion(queue)
        # 1 initial launch + 2 bounded recovery retries.
        assert spawn.await_count == 3
        status_events = [e for e in events if e.type == AgentStreamEventType.STATUS]
        assert [e.payload["attempt"] for e in status_events] == [1, 2]
        error_events = [e for e in events if e.type == AgentStreamEventType.ERROR]
        assert len(error_events) == 1
        message = error_events[0].payload["message"]
        # The raw, unactionable literal must not be the final user-facing text.
        assert message != verification_error
        assert "verification" in message.lower()
        assert "resend" in message.lower()
        completions = [e for e in events if e.type == AgentStreamEventType.TURN_COMPLETED]
        assert len(completions) == 1
        assert completions[0].turn_id == "verify-exhaust"
        assert completions[0].payload["status"] == "failed"
        assert not tailer.hard_failed
    finally:
        await tailer.stop()


async def test_persistent_tailer_generic_permission_denied_403_fails_without_retry(
    persistent_native, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A 403 that does NOT carry the verify-account wording is a genuine
    # permission denial and must still fail immediately with no process
    # rotation, proving the verification carve-out is narrowly scoped.
    native, spawn, processes = persistent_native
    tailer = _make_tailer(native, monkeypatch, tmp_path)
    queue = await tailer.subscribe()
    genuine_denial = "PERMISSION_DENIED (code 403): caller does not have permission"
    try:
        await tailer.send_message("prompt", [], client_turn_id="genuine-403-turn")
        _emit(processes[0], {"event": "init", "conversation_id": "conv-genuine-403"})
        _emit(
            processes[0],
            {"event": "result", "result": {"status": "ERROR", "error": genuine_denial}},
        )
        processes[0].returncode = 1
        processes[0].stdout.push(b"")

        events = await _through_completion(queue)
        assert spawn.await_count == 1
        assert [e for e in events if e.type == AgentStreamEventType.STATUS] == []
        error_events = [e for e in events if e.type == AgentStreamEventType.ERROR]
        assert len(error_events) == 1
        assert "caller does not have permission" in error_events[0].payload["message"]
        completions = [e for e in events if e.type == AgentStreamEventType.TURN_COMPLETED]
        assert len(completions) == 1
        assert completions[0].payload["status"] == "failed"
    finally:
        await tailer.stop()
