"""Offline unit tests for the opt-in official Cursor Python SDK bridge transport."""

from __future__ import annotations

import asyncio
import base64
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Dict, List, Optional
from unittest.mock import AsyncMock

import pytest
from cursor_sdk import (
    AgentOptions,
    CustomToolContext,
    DeleteToolApprovalRequest,
    McpToolApprovalRequest,
    ReadToolApprovalRequest,
    RunResult,
    SDKAssistantMessage,
    SDKStatusMessage,
    SDKSummaryMessage,
    SDKTaskMessage,
    SDKThinkingMessage,
    SDKToolUseMessage,
    SDKUsageMessage,
    SendOptions,
    ShellToolApprovalRequest,
    ShellToolCallDeltaUpdate,
    SummaryCompletedUpdate,
    SummaryStartedUpdate,
    TextBlock,
    TextDeltaUpdate,
    ThinkingDeltaUpdate,
    TokenUsage,
    ToolApprovalDecision,
    ToolApprovalRequest,
    ToolApproved,
    ToolCallCompletedUpdate,
    ToolCallStartedUpdate,
    ToolRejected,
    TurnEndedUpdate,
    UserMessage,
    WriteToolApprovalRequest,
)

from claude_hub.models import (
    AgentStreamEvent,
    AgentStreamEventType,
    AgentType,
    ChatMode,
    ExecutionTarget,
    ManagedSession,
    ManagedSessionStatus,
    SessionKind,
    WorkspaceSessionRole,
)
from claude_hub.services.agent_stream.base import NormalizeContext
from claude_hub.services.agent_stream.cursor_cli_transcript import CursorCliTranscriptAdapter
from claude_hub.services.agent_stream.native import (
    HUB_ASK_USER_INPUT_SCHEMA,
    HUB_ASK_USER_TOOL_NAME,
    CursorNativeSession,
    CursorSdkNativeSession,
    create_native_session,
    cursor_sdk_state_root,
    cursor_sdk_transport_enabled,
)
from claude_hub.services.agent_stream.providers import cursor_sdk as cursor_sdk_mod
from claude_hub.services.agent_stream.registry import get_adapter_for_session

_VALID_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)


def _make_session(
    *,
    cursor_transport: str = "native",
    env: Optional[Dict[str, str]] = None,
    workspace_path: str = "/tmp/cursor-sdk-workspace",
    agent_session_id: Optional[str] = None,
    agent_session_id_verified: bool = False,
    solo_mode: bool = False,
) -> ManagedSession:
    return ManagedSession(
        id="sess-cursor-sdk-1",
        workspace_id="ws-cursor-sdk",
        tab_id="tab-cursor-sdk-1",
        role=WorkspaceSessionRole.WORKER,
        agent_type=AgentType.CURSOR,
        session_kind=SessionKind.CHAT,
        target=ExecutionTarget.LOCAL,
        status=ManagedSessionStatus.IDLE,
        title="cursor sdk test",
        workspace_path=workspace_path,
        tmux_session="tmux-cursor-sdk-1",
        cursor_transport=cursor_transport,
        env=dict(env or {}),
        agent_session_id=agent_session_id,
        agent_session_id_verified=agent_session_id_verified,
        solo_mode=solo_mode,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )


class _FakeRun:
    def __init__(
        self,
        *,
        run_id: str = "run-1",
        agent_id: str = "sdk-agent-1",
        deltas: Optional[List[Any]] = None,
        stream_items: Optional[List[Any]] = None,
        result: Optional[RunResult] = None,
        wait_gate: Optional[asyncio.Event] = None,
        stream_error: Optional[BaseException] = None,
        on_delta_cb: Optional[Callable[[Any], None]] = None,
    ) -> None:
        self.id = run_id
        self.agent_id = agent_id
        self._deltas = list(deltas or [])
        self._stream_items = list(stream_items or [])
        self._result = result or RunResult(
            id=run_id,
            agent_id=agent_id,
            status="finished",
            result=" Done",
        )
        self._wait_gate = wait_gate
        self._stream_error = stream_error
        self._on_delta_cb = on_delta_cb
        self.cancelled = False
        self._cancel_event = asyncio.Event()

    async def stream(self) -> AsyncIterator[Any]:
        for delta in self._deltas:
            if self._on_delta_cb is not None:
                self._on_delta_cb(delta)
            await asyncio.sleep(0)
        if self._stream_error is not None:
            raise self._stream_error
        for item in self._stream_items:
            yield item
            await asyncio.sleep(0)

    async def wait(self) -> RunResult:
        if self._wait_gate is not None:
            done, _ = await asyncio.wait(
                [
                    asyncio.create_task(self._wait_gate.wait()),
                    asyncio.create_task(self._cancel_event.wait()),
                ],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                await task
        if self.cancelled:
            return RunResult(
                id=self.id,
                agent_id=self.agent_id,
                status="cancelled",
            )
        return self._result

    async def cancel(self) -> None:
        self.cancelled = True
        self._cancel_event.set()


class _FakeAgent:
    def __init__(
        self,
        agent_id: str = "sdk-agent-1",
        *,
        options: Optional[AgentOptions] = None,
        run_factory: Optional[Callable[[UserMessage, SendOptions], _FakeRun]] = None,
    ) -> None:
        self.agent_id = agent_id
        self.options = options
        self._run_factory = run_factory
        self.sent_calls: List[tuple[UserMessage, SendOptions]] = []
        self.closed = False

    async def send(self, message: UserMessage, options: SendOptions) -> _FakeRun:
        self.sent_calls.append((message, options))
        if self._run_factory is not None:
            return self._run_factory(message, options)
        return _FakeRun(agent_id=self.agent_id, on_delta_cb=options.on_delta)

    async def close(self) -> None:
        self.closed = True


class _FakeClient:
    def __init__(self, *, returncode: Optional[int] = None) -> None:
        self.closed = False
        self.unregistered_agents: List[str] = []
        self._owned_bridge = SimpleNamespace(process=SimpleNamespace(returncode=returncode))

    def _unregister_custom_tools(self, agent_id: str) -> None:
        self.unregistered_agents.append(agent_id)

    async def aclose(self) -> None:
        self.closed = True


async def _drain_until_terminal(
    native: CursorSdkNativeSession,
    adapter: CursorCliTranscriptAdapter,
    ctx: NormalizeContext,
) -> List[AgentStreamEvent]:
    collected: List[AgentStreamEvent] = []
    while True:
        raw = await asyncio.wait_for(native.read_line(), timeout=2.0)
        assert raw is not None
        evs = adapter.normalize_line(raw, ctx)
        collected.extend(evs)
        if any(e.type == AgentStreamEventType.TURN_COMPLETED for e in evs):
            native.acknowledge_turn_complete()
            break
    return collected


# ── 1. Feature flag & default ACP fallback ───────────────────────────────────


def test_default_cursor_transport_remains_acp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_HUB_CURSOR_TRANSPORT", raising=False)
    monkeypatch.delenv("CURSOR_TRANSPORT", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_CURSOR_SDK_TRANSPORT", raising=False)
    default_session = _make_session(cursor_transport="native")
    assert cursor_sdk_transport_enabled(default_session) is False
    transport = create_native_session(default_session)
    assert isinstance(transport, CursorNativeSession)
    assert not isinstance(transport, CursorSdkNativeSession)
    acp_session = _make_session(cursor_transport="acp")
    assert cursor_sdk_transport_enabled(acp_session) is False
    assert isinstance(create_native_session(acp_session), CursorNativeSession)


def test_opt_in_feature_flags_select_cursor_sdk_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CLAUDE_HUB_CURSOR_TRANSPORT", raising=False)
    monkeypatch.delenv("CURSOR_TRANSPORT", raising=False)
    monkeypatch.delenv("CLAUDE_HUB_CURSOR_SDK_TRANSPORT", raising=False)
    # 1) Explicit session.cursor_transport == "sdk"
    sdk_session = _make_session(cursor_transport="sdk")
    assert cursor_sdk_transport_enabled(sdk_session) is True
    transport = create_native_session(sdk_session)
    assert isinstance(transport, CursorSdkNativeSession)
    assert transport.adapter_id == "cursor-sdk"
    # Adapter registry recognizes cursor_transport="sdk"
    adapter = get_adapter_for_session(sdk_session)
    assert isinstance(adapter, CursorCliTranscriptAdapter)
    # 2) Session env flag
    env_session = _make_session(
        cursor_transport="native",
        env={"CLAUDE_HUB_CURSOR_TRANSPORT": "sdk"},
    )
    assert cursor_sdk_transport_enabled(env_session) is True
    assert isinstance(create_native_session(env_session), CursorSdkNativeSession)
    # 3) Boolean env flag CLAUDE_HUB_CURSOR_SDK_TRANSPORT=1
    bool_env_session = _make_session(
        cursor_transport="native",
        env={"CLAUDE_HUB_CURSOR_SDK_TRANSPORT": "1"},
    )
    assert cursor_sdk_transport_enabled(bool_env_session) is True
    # 4) Explicit cursor_transport="acp" overrides process env SDK flag
    monkeypatch.setenv("CLAUDE_HUB_CURSOR_TRANSPORT", "sdk")
    explicit_acp = _make_session(cursor_transport="acp")
    assert cursor_sdk_transport_enabled(explicit_acp) is False
    assert isinstance(create_native_session(explicit_acp), CursorNativeSession)


# ── 2. Isolated state_root, workspace & create vs resume selection ───────────


@pytest.mark.asyncio
async def test_launch_bridge_uses_isolated_state_root_and_creates_fresh_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_state_root = cursor_sdk_state_root()
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir(parents=True)
    fake_client = _FakeClient()
    fake_agent = _FakeAgent(agent_id="sdk-created-agent-42")
    launch_calls: List[Dict[str, Any]] = []
    create_calls: List[Dict[str, Any]] = []

    async def _fake_launch_bridge(**kwargs: Any) -> _FakeClient:
        launch_calls.append(kwargs)
        return fake_client

    async def _fake_create(
        options: AgentOptions, *, client: Any, api_key: Any = None, **kwargs: Any
    ) -> _FakeAgent:
        create_calls.append({"options": options, "client": client, "api_key": api_key})
        fake_agent.options = options
        return fake_agent

    monkeypatch.setattr(cursor_sdk_mod.AsyncClient, "launch_bridge", _fake_launch_bridge)
    monkeypatch.setattr(cursor_sdk_mod.AsyncAgent, "create", _fake_create)
    resume_mock = AsyncMock()
    monkeypatch.setattr(cursor_sdk_mod.AsyncAgent, "resume", resume_mock)
    persisted_ids: List[str] = []
    # Unverified placeholder session ID must NOT trigger resume
    session = _make_session(
        cursor_transport="sdk",
        workspace_path=str(workspace_dir),
        agent_session_id="unverified-placeholder-uuid",
        agent_session_id_verified=False,
        env={"CURSOR_MODEL": "claude-sonnet-4-6"},
    )
    native = CursorSdkNativeSession(
        session,
        conversation_id_persist=persisted_ids.append,
    )
    try:
        await native.start()
        assert len(launch_calls) == 1
        assert Path(launch_calls[0]["state_root"]) == expected_state_root
        assert expected_state_root.is_dir()
        assert Path(launch_calls[0]["workspace"]) == workspace_dir.resolve()
        resume_mock.assert_not_awaited()
        assert len(create_calls) == 1
        opts: AgentOptions = create_calls[0]["options"]
        assert opts.model == "claude-sonnet-4-6"
        assert opts.mode == "agent"
        assert opts.disallowed_tools == ("askQuestion",)
        assert isinstance(opts.local, cursor_sdk_mod.LocalAgentOptions)
        assert Path(opts.local.cwd or "") == workspace_dir.resolve()
        assert HUB_ASK_USER_TOOL_NAME in (opts.local.custom_tools or {})
        assert callable(opts.local.on_tool_approval)
        assert native.active_thread_id == "sdk-created-agent-42"
        assert persisted_ids == ["sdk-created-agent-42"]
    finally:
        await native.stop()
        assert fake_agent.closed is True
        assert fake_client.closed is True


@pytest.mark.asyncio
async def test_resume_verified_sdk_agent_and_reject_legacy_acp_session_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path / "runtime"))
    fake_client = _FakeClient()
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncClient,
        "launch_bridge",
        AsyncMock(return_value=fake_client),
    )
    resumed_agent = _FakeAgent(agent_id="verified-sdk-agent-99")
    resume_mock = AsyncMock(return_value=resumed_agent)
    create_mock = AsyncMock(return_value=_FakeAgent(agent_id="fresh-sdk-agent-100"))
    monkeypatch.setattr(cursor_sdk_mod.AsyncAgent, "resume", resume_mock)
    monkeypatch.setattr(cursor_sdk_mod.AsyncAgent, "create", create_mock)
    # Case A: Verified SDK agent ID -> calls AsyncAgent.resume
    session_ok = _make_session(
        cursor_transport="sdk",
        workspace_path=str(tmp_path),
        agent_session_id="verified-sdk-agent-99",
        agent_session_id_verified=True,
    )
    native_ok = CursorSdkNativeSession(session_ok)
    await native_ok.start()
    resume_mock.assert_awaited_once()
    assert resume_mock.await_args is not None
    assert resume_mock.await_args.args[0] == "verified-sdk-agent-99"
    create_mock.assert_not_awaited()
    await native_ok.stop()
    # Case B: Verified legacy ACP session ID (backed by acp-sessions/<sid>/store.db)
    # must NOT be reinterpreted as an SDK agent ID -> falls back to AsyncAgent.create.
    resume_mock.reset_mock()
    create_mock.reset_mock()
    cursor_cfg_dir = tmp_path / "cursor_cfg"
    legacy_sid = "legacy-acp-sid-77"
    legacy_store = cursor_cfg_dir / "acp-sessions" / legacy_sid / "store.db"
    legacy_store.parent.mkdir(parents=True)
    legacy_store.write_bytes(b"SQLite format 3\x00")
    session_legacy = _make_session(
        cursor_transport="sdk",
        workspace_path=str(tmp_path),
        agent_session_id=legacy_sid,
        agent_session_id_verified=True,
        env={"CURSOR_CONFIG_DIR": str(cursor_cfg_dir)},
    )
    native_legacy = CursorSdkNativeSession(session_legacy)
    await native_legacy.start()
    resume_mock.assert_not_awaited()
    create_mock.assert_awaited_once()
    assert native_legacy.active_thread_id == "fresh-sdk-agent-100"
    await native_legacy.stop()


# ── 3. Text & image send payload construction ────────────────────────────────


@pytest.mark.asyncio
async def test_send_message_builds_user_message_with_base64_images_and_enable_deltas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path / "runtime"))
    fake_client = _FakeClient()
    fake_agent = _FakeAgent(agent_id="sdk-img-agent")
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncClient,
        "launch_bridge",
        AsyncMock(return_value=fake_client),
    )
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncAgent,
        "create",
        AsyncMock(return_value=fake_agent),
    )
    session = _make_session(
        cursor_transport="sdk",
        workspace_path=str(tmp_path),
        env={"CURSOR_MODEL": "gpt-5.4-high"},
    )
    native = CursorSdkNativeSession(session)
    adapter = CursorCliTranscriptAdapter()
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="turn-img-1",
        main_thread_id="sdk-img-agent",
    )
    try:
        await native.set_mode(ChatMode.PLAN.value)
        await native.send_message("Inspect this screenshot", [_VALID_PNG])
        assert native._staged_images == []
        assert len(fake_agent.sent_calls) == 1
        user_msg, send_opts = fake_agent.sent_calls[0]
        msg_json = user_msg.to_json()
        assert msg_json["text"].endswith("Inspect this screenshot")
        assert msg_json["images"] == [
            {
                "data": {
                    "data": base64.b64encode(_VALID_PNG).decode("ascii"),
                    "mimeType": "image/png",
                }
            }
        ]
        opts_json = send_opts.to_json()
        assert opts_json["model"] == {"id": "gpt-5.4-high"}
        assert send_opts.mode == "plan"
        assert opts_json["mode"] == "AGENT_MODE_OPTION_PLAN"
        assert opts_json["enableDeltas"] is True
        events = await _drain_until_terminal(native, adapter, ctx)
        assert any(e.type == AgentStreamEventType.TEXT_DELTA for e in events)
        assert events[-1].type == AgentStreamEventType.TURN_COMPLETED
        assert events[-1].payload["status"] == "completed"
    finally:
        await native.stop()


@pytest.mark.asyncio
async def test_send_message_rejects_invalid_image_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path / "runtime"))
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncClient,
        "launch_bridge",
        AsyncMock(return_value=_FakeClient()),
    )
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncAgent,
        "create",
        AsyncMock(return_value=_FakeAgent()),
    )
    native = CursorSdkNativeSession(_make_session(cursor_transport="sdk"))
    try:
        with pytest.raises(ValueError, match="unsupported image format"):
            await native.send_message("bad image", [b"not-an-image"])
        assert native.turn_in_flight is False
    finally:
        await native.stop()


# ── 4. Event, tool, subagent, usage & error mapping ──────────────────────────


@pytest.mark.asyncio
async def test_stream_events_tools_subagents_and_usage_normalize_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path / "runtime"))
    fake_client = _FakeClient()
    usage_obj = TokenUsage(
        input_tokens=120,
        output_tokens=45,
        cache_read_tokens=300,
        cache_write_tokens=50,
        total_tokens=515,
        reasoning_tokens=15,
    )

    def _make_run(msg: UserMessage, opts: SendOptions) -> _FakeRun:
        return _FakeRun(
            run_id="run-rich-1",
            agent_id="sdk-agent-rich",
            deltas=[
                ThinkingDeltaUpdate(type="thinking-delta", text="Analyzing repo..."),
                ToolCallStartedUpdate(
                    type="tool-call-started",
                    call_id="tc-shell-1",
                    model_call_id="mc-1",
                    tool_call={"name": "Shell", "args": {"command": "pytest -q"}},
                ),
                ShellToolCallDeltaUpdate(
                    type="shell-tool-call-delta",
                    call_id="tc-shell-1",
                    model_call_id="mc-1",
                    stream="stdout",
                    content="12 passed in 0.4s\n",
                ),
                ToolCallCompletedUpdate(
                    type="tool-call-completed",
                    call_id="tc-shell-1",
                    model_call_id="mc-1",
                    tool_call={"name": "Shell", "args": {"command": "pytest -q"}},
                ),
                TextDeltaUpdate(type="text-delta", text="All tests "),
                TextDeltaUpdate(type="text-delta", text="passed!"),
                SummaryStartedUpdate(type="summary-started"),
                SummaryCompletedUpdate(type="summary-completed"),
            ],
            stream_items=[
                SDKTaskMessage(
                    type="task",
                    agent_id="sdk-agent-rich",
                    run_id="sub-task-1",
                    status="running",
                    text="Inspecting backend",
                ),
                SDKTaskMessage(
                    type="task",
                    agent_id="sdk-agent-rich",
                    run_id="sub-task-1",
                    status="completed",
                    text="Inspecting backend",
                ),
            ],
            result=RunResult(
                id="run-rich-1",
                agent_id="sdk-agent-rich",
                status="finished",
                result="All tests passed!",
                usage=usage_obj,
            ),
            on_delta_cb=opts.on_delta,
        )

    fake_agent = _FakeAgent(agent_id="sdk-agent-rich", run_factory=_make_run)
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncClient,
        "launch_bridge",
        AsyncMock(return_value=fake_client),
    )
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncAgent,
        "create",
        AsyncMock(return_value=fake_agent),
    )
    session = _make_session(cursor_transport="sdk", workspace_path=str(tmp_path))
    native = CursorSdkNativeSession(session)
    adapter = CursorCliTranscriptAdapter()
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="turn-rich-1",
        main_thread_id="sdk-agent-rich",
    )
    try:
        await native.send_message("Run tests", [])
        events = await _drain_until_terminal(native, adapter, ctx)
        thinking = [
            e.payload["text"] for e in events if e.type == AgentStreamEventType.THINKING_DELTA
        ]
        assert "".join(thinking) == "Analyzing repo..."
        text_deltas = [
            e.payload["text"] for e in events if e.type == AgentStreamEventType.TEXT_DELTA
        ]
        assert "".join(text_deltas) == "All tests passed!"
        tc_started = [e for e in events if e.type == AgentStreamEventType.TOOL_CALL_STARTED]
        assert len(tc_started) == 1
        assert tc_started[0].call_id == "tc-shell-1"
        assert tc_started[0].payload["name"] == "Shell"
        tc_completed = [e for e in events if e.type == AgentStreamEventType.TOOL_CALL_COMPLETED]
        assert len(tc_completed) == 1
        assert tc_completed[0].call_id == "tc-shell-1"
        assert tc_completed[0].payload["status"] == "completed"
        assert "12 passed in 0.4s" in str(tc_completed[0].payload.get("result") or "")
        status_events = [e for e in events if e.type == AgentStreamEventType.STATUS]
        assert any("Summarizing" in str(e.payload.get("text")) for e in status_events)
        assert any(e.payload.get("provider_status") == "subagent_lifecycle" for e in status_events)
        done_ev = events[-1]
        assert done_ev.type == AgentStreamEventType.TURN_COMPLETED
        assert done_ev.payload["status"] == "completed"
        usage = done_ev.payload["usage"]
        # Cursor input_tokens (120) + cache_read (300) + cache_write (50) = 470
        assert usage["input"] == 470
        assert usage["cached"] == 300
        assert usage["cache_write"] == 50
        assert usage["output"] == 45
        assert usage["reasoning"] == 15
    finally:
        await native.stop()


@pytest.mark.asyncio
async def test_failed_run_result_emits_error_and_failed_turn_completed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path / "runtime"))
    fake_client = _FakeClient()

    def _make_failed_run(msg: UserMessage, opts: SendOptions) -> _FakeRun:
        return _FakeRun(
            run_id="run-err-1",
            agent_id="sdk-agent-err",
            result=RunResult(
                id="run-err-1",
                agent_id="sdk-agent-err",
                status="error",
                error_code="auth_failed",
                error_message="The provider refused to serve this request based on the content",
            ),
            on_delta_cb=opts.on_delta,
        )

    fake_agent = _FakeAgent(agent_id="sdk-agent-err", run_factory=_make_failed_run)
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncClient,
        "launch_bridge",
        AsyncMock(return_value=fake_client),
    )
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncAgent,
        "create",
        AsyncMock(return_value=fake_agent),
    )
    session = _make_session(cursor_transport="sdk", workspace_path=str(tmp_path))
    native = CursorSdkNativeSession(session)
    adapter = CursorCliTranscriptAdapter()
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="turn-err-1",
        main_thread_id="sdk-agent-err",
    )
    try:
        await native.send_message("trigger error", [])
        events = await _drain_until_terminal(native, adapter, ctx)
        err_events = [e for e in events if e.type == AgentStreamEventType.ERROR]
        assert len(err_events) == 1
        assert "content safety filter" in err_events[0].payload["message"]
        assert events[-1].type == AgentStreamEventType.TURN_COMPLETED
        assert events[-1].payload["status"] == "failed"
    finally:
        await native.stop()


# ── 5. Tool approvals (shell/write/delete/read/mcp) & thread-safe callbacks ──


@pytest.mark.asyncio
async def test_tool_approval_requests_map_to_hub_cards_and_resolve_futures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path / "runtime"))
    fake_client = _FakeClient()
    fake_agent = _FakeAgent(agent_id="sdk-agent-perm")
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncClient,
        "launch_bridge",
        AsyncMock(return_value=fake_client),
    )
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncAgent,
        "create",
        AsyncMock(return_value=fake_agent),
    )
    session = _make_session(cursor_transport="sdk", workspace_path=str(tmp_path))
    native = CursorSdkNativeSession(session)
    await native.start()
    native._begin_turn()
    adapter = CursorCliTranscriptAdapter()
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="turn-perm-1",
        main_thread_id="sdk-agent-perm",
    )
    try:
        # 1) Shell approval from a background worker thread (simulating ToolCallbackServer)
        shell_req = ShellToolApprovalRequest(
            kind="shell",
            command="rm -rf build/",
            working_directory=str(tmp_path),
            tool_call_id="tc-shell-perm",
            reason="Clean build artifacts",
        )
        decision_box: Dict[str, Any] = {}

        def _worker() -> None:
            decision_box["shell"] = native.invoke_tool_approval_threadsafe(shell_req, timeout=5.0)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        notif = await asyncio.wait_for(native.read_line(), timeout=2.0)
        assert notif is not None
        evs = adapter.normalize_line(notif, ctx)
        assert [e.type for e in evs] == [
            AgentStreamEventType.TOOL_CALL_STARTED,
            AgentStreamEventType.APPROVAL_REQUIRED,
        ]
        approval_ev = evs[1]
        assert approval_ev.call_id == "permission:tc-shell-perm"
        assert "rm -rf build/" in approval_ev.payload["questions"][0]["prompt"]
        consumed = await native.answer_pending_question(
            [{"questionId": "permission:tc-shell-perm", "selected": ["Approve"]}],
            expected_call_id="permission:tc-shell-perm",
        )
        assert consumed is True
        await asyncio.to_thread(t.join, 2.0)
        assert decision_box["shell"] == ToolApproved()
        done_notif = await asyncio.wait_for(native.read_line(), timeout=2.0)
        assert done_notif is not None
        done_evs = adapter.normalize_line(done_notif, ctx)
        assert [e.type for e in done_evs] == [AgentStreamEventType.TOOL_CALL_COMPLETED]
        # 2) Write, Delete, Read, and MCP approval requests (Reject & Reject+Stop)
        approval_cases: List[tuple[ToolApprovalRequest, str, ToolApprovalDecision]] = [
            (
                WriteToolApprovalRequest(
                    kind="write",
                    path="src/app.py",
                    is_new_file=False,
                    diff="+print('hi')",
                    tool_call_id="tc-write-1",
                ),
                "Reject",
                ToolRejected(reason="Rejected by user", interrupt=False),
            ),
            (
                DeleteToolApprovalRequest(
                    kind="delete",
                    path="old.txt",
                    tool_call_id="tc-del-1",
                ),
                "Reject & Stop",
                ToolRejected(
                    reason="Rejected and interrupted by user",
                    interrupt=True,
                ),
            ),
            (
                ReadToolApprovalRequest(
                    kind="read",
                    path="/etc/hosts",
                    tool_call_id="tc-read-1",
                    reason="Check host mapping",
                ),
                "Approve",
                ToolApproved(),
            ),
            (
                McpToolApprovalRequest(
                    kind="mcp",
                    server_name="github",
                    tool_name="create_issue",
                    args={"title": "Bug"},
                    tool_call_id="tc-mcp-1",
                ),
                "Approve",
                ToolApproved(),
            ),
        ]
        for req, answer_label, expected_decision in approval_cases:
            task = asyncio.create_task(native._on_tool_approval(req))
            card_notif = await asyncio.wait_for(native.read_line(), timeout=2.0)
            assert card_notif is not None
            qid = f"permission:{getattr(req, 'tool_call_id', '')}"
            ok = await native.answer_pending_question(
                [{"questionId": qid, "selected": [answer_label]}],
                expected_call_id=qid,
            )
            assert ok is True
            assert await asyncio.wait_for(task, timeout=2.0) == expected_decision
            comp = await asyncio.wait_for(native.read_line(), timeout=2.0)
            assert comp is not None
    finally:
        await native.stop()


@pytest.mark.asyncio
async def test_solo_mode_auto_approves_in_default_mode_but_prompts_in_plan_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path / "runtime"))
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncClient,
        "launch_bridge",
        AsyncMock(return_value=_FakeClient()),
    )
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncAgent,
        "create",
        AsyncMock(return_value=_FakeAgent()),
    )
    session = _make_session(
        cursor_transport="sdk",
        workspace_path=str(tmp_path),
        solo_mode=True,
    )
    native = CursorSdkNativeSession(session)
    await native.start()
    native._begin_turn()
    try:
        req = ShellToolApprovalRequest(
            kind="shell",
            command="ls",
            working_directory=str(tmp_path),
            tool_call_id="tc-solo-1",
        )
        # Default mode + solo_mode=True -> immediate ToolApproved()
        decision = await native._on_tool_approval(req)
        assert decision == ToolApproved()
        assert native._pending_permissions == {}
        # Plan mode + solo_mode=True -> still prompts
        native._end_turn()
        await native.set_mode(ChatMode.PLAN.value)
        native._begin_turn()
        req_plan = ShellToolApprovalRequest(
            kind="shell",
            command="rm -rf /tmp/x",
            working_directory=str(tmp_path),
            tool_call_id="tc-plan-1",
        )
        approval_task = asyncio.create_task(native._on_tool_approval(req_plan))
        notif = await asyncio.wait_for(native.read_line(), timeout=2.0)
        assert notif is not None
        await native.answer_pending_question(
            [{"questionId": "permission:tc-plan-1", "selected": ["Reject"]}],
            expected_call_id="permission:tc-plan-1",
        )
        res = await asyncio.wait_for(approval_task, timeout=2.0)
        assert res == ToolRejected(reason="Rejected by user", interrupt=False)
    finally:
        await native.stop()


# ── 6. Custom `hub_ask_user` question tool, idempotency & cancellation ───────


@pytest.mark.asyncio
async def test_hub_ask_user_tool_schema_answer_correlation_and_duplicate_idempotency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path / "runtime"))
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncClient,
        "launch_bridge",
        AsyncMock(return_value=_FakeClient()),
    )
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncAgent,
        "create",
        AsyncMock(return_value=_FakeAgent(agent_id="sdk-agent-ask")),
    )
    assert "questions" in HUB_ASK_USER_INPUT_SCHEMA["properties"]
    assert HUB_ASK_USER_INPUT_SCHEMA["required"] == ["questions"]
    session = _make_session(cursor_transport="sdk", workspace_path=str(tmp_path))
    native = CursorSdkNativeSession(session)
    await native.start()
    native._begin_turn()
    adapter = CursorCliTranscriptAdapter()
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="turn-ask-1",
        main_thread_id="sdk-agent-ask",
    )
    tool_args = {
        "title": "Choose deployment target",
        "questions": [
            {
                "id": "env_target",
                "prompt": "Which environment should we deploy to?",
                "allow_multiple": False,
                "options": [
                    {"id": "staging", "label": "Staging (Recommended)"},
                    {"id": "prod", "label": "Production"},
                ],
            }
        ],
    }
    try:
        # Invoke hub_ask_user from a background thread (like ToolCallbackServer)
        result_box: Dict[str, Any] = {}

        def _call_tool() -> None:
            result_box["first"] = native.invoke_hub_ask_user_threadsafe(
                tool_args,
                CustomToolContext(tool_call_id="call-ask-101"),
                timeout=5.0,
            )

        worker = threading.Thread(target=_call_tool, daemon=True)
        worker.start()
        notif = await asyncio.wait_for(native.read_line(), timeout=2.0)
        assert notif is not None
        evs = adapter.normalize_line(notif, ctx)
        assert [e.type for e in evs] == [
            AgentStreamEventType.TOOL_CALL_STARTED,
            AgentStreamEventType.APPROVAL_REQUIRED,
        ]
        assert evs[1].call_id == "call-ask-101"
        assert evs[1].payload["title"] == "Choose deployment target"
        # Duplicate in-flight delivery with the same tool_call_id shares the future
        # and does NOT enqueue a second question card.
        dup_task = asyncio.create_task(
            native._execute_hub_ask_user(tool_args, CustomToolContext(tool_call_id="call-ask-101"))
        )
        await asyncio.sleep(0.05)
        assert native._notification_queue.empty()
        # Answer using option display label + custom freeform text
        answered = await native.answer_pending_question(
            [
                {
                    "questionId": "env_target",
                    "selected": ["Staging (Recommended)", "us-east-1"],
                }
            ],
            expected_call_id="call-ask-101",
        )
        assert answered is True
        await asyncio.to_thread(worker.join, 2.0)
        dup_res = await asyncio.wait_for(dup_task, timeout=2.0)
        expected = {
            "outcome": "answered",
            "answers": [
                {
                    "questionId": "env_target",
                    "selectedOptionIds": ["staging", "us-east-1"],
                }
            ],
            "selectedOptionIds": {"env_target": ["staging", "us-east-1"]},
        }
        assert result_box["first"] == expected
        assert dup_res == expected
        # Post-resolution duplicate callback returns cached result immediately
        cached_res = await native._execute_hub_ask_user(
            tool_args, CustomToolContext(tool_call_id="call-ask-101")
        )
        assert cached_res == expected
        assert native._notification_queue.qsize() == 1  # only the completed notif
        done_notif = await asyncio.wait_for(native.read_line(), timeout=2.0)
        assert done_notif is not None
        done_evs = adapter.normalize_line(done_notif, ctx)
        assert [e.type for e in done_evs] == [AgentStreamEventType.TOOL_CALL_COMPLETED]
    finally:
        await native.stop()


@pytest.mark.asyncio
async def test_cancel_active_turn_cancels_run_and_cleans_up_pending_futures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path / "runtime"))
    fake_client = _FakeClient()
    wait_gate = asyncio.Event()
    created_runs: List[_FakeRun] = []

    def _make_blocking_run(msg: UserMessage, opts: SendOptions) -> _FakeRun:
        run = _FakeRun(
            run_id="run-cancel-1",
            agent_id="sdk-agent-cancel",
            wait_gate=wait_gate,
            on_delta_cb=opts.on_delta,
        )
        created_runs.append(run)
        return run

    fake_agent = _FakeAgent(agent_id="sdk-agent-cancel", run_factory=_make_blocking_run)
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncClient,
        "launch_bridge",
        AsyncMock(return_value=fake_client),
    )
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncAgent,
        "create",
        AsyncMock(return_value=fake_agent),
    )
    session = _make_session(cursor_transport="sdk", workspace_path=str(tmp_path))
    native = CursorSdkNativeSession(session)
    try:
        await native.send_message("Long task", [])
        assert native.turn_in_flight is True
        assert len(created_runs) == 1
        # Start a pending hub_ask_user and a pending tool approval
        q_task = asyncio.create_task(
            native._execute_hub_ask_user(
                {
                    "questions": [
                        {
                            "id": "q1",
                            "prompt": "Continue?",
                            "options": [{"id": "yes", "label": "Yes"}],
                        }
                    ]
                },
                CustomToolContext(tool_call_id="ask-cancel-1"),
            )
        )
        p_task = asyncio.create_task(
            native._on_tool_approval(
                ShellToolApprovalRequest(
                    kind="shell",
                    command="sleep 10",
                    working_directory=str(tmp_path),
                    tool_call_id="perm-cancel-1",
                )
            )
        )
        await asyncio.sleep(0.05)
        assert "ask-cancel-1" in native._pending_questions
        assert "perm-cancel-1" in native._pending_permissions
        await native.cancel_active_turn()
        assert created_runs[0].cancelled is True
        assert native.turn_in_flight is False
        assert native._pending_questions == {}
        assert native._pending_permissions == {}
        q_res = await asyncio.wait_for(q_task, timeout=2.0)
        assert q_res["outcome"] == "cancelled"
        p_res = await asyncio.wait_for(p_task, timeout=2.0)
        assert isinstance(p_res, ToolRejected)
        assert p_res.interrupt is True
    finally:
        await native.stop()
        assert fake_agent.closed is True
        assert fake_client.closed is True


@pytest.mark.asyncio
async def test_real_sdk_tool_callback_server_loopback_integration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify real ``cursor_sdk._tool_callback.ToolCallbackServer`` HTTP thread
    bridges ``hub_ask_user`` and ``on_tool_approval`` to Hub's asyncio loop."""
    import json as _json
    import urllib.request

    from cursor_sdk._tool_callback import TOOL_CALLBACK_SERVICE, ToolCallbackServer

    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path / "runtime"))
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncClient,
        "launch_bridge",
        AsyncMock(return_value=_FakeClient()),
    )
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncAgent,
        "create",
        AsyncMock(return_value=_FakeAgent(agent_id="sdk-cb-agent")),
    )
    session = _make_session(cursor_transport="sdk", workspace_path=str(tmp_path))
    native = CursorSdkNativeSession(session)
    await native.start()
    native._begin_turn()
    cb_server = ToolCallbackServer(loop=asyncio.get_running_loop())
    cb_server.register_agent(
        "sdk-cb-agent",
        native._custom_tools_mapping(),
        native._on_tool_approval,
    )
    endpoint = cb_server.endpoint

    def _post_callback(method: str, body: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{endpoint.url}{TOOL_CALLBACK_SERVICE}/{method}"
        data = _json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "Authorization": f"Bearer {endpoint.auth_token}",
            },
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=5.0) as resp:
            return dict(_json.loads(resp.read().decode("utf-8")))

    try:
        # 1) CallCustomTool -> hub_ask_user over real HTTP callback server
        tool_fut = asyncio.create_task(
            asyncio.to_thread(
                _post_callback,
                "CallCustomTool",
                {
                    "agentId": "sdk-cb-agent",
                    "toolName": HUB_ASK_USER_TOOL_NAME,
                    "toolCallId": "cb-ask-1",
                    "args": {
                        "title": "Pick mode",
                        "questions": [
                            {
                                "id": "mode_q",
                                "prompt": "Fast or safe?",
                                "options": [
                                    {"id": "fast", "label": "Fast"},
                                    {"id": "safe", "label": "Safe"},
                                ],
                            }
                        ],
                    },
                },
            )
        )
        card = await asyncio.wait_for(native.read_line(), timeout=2.0)
        assert card is not None and card["call_id"] == "cb-ask-1"
        ok = await native.answer_pending_question(
            [{"questionId": "mode_q", "selected": ["Safe"]}],
            expected_call_id="cb-ask-1",
        )
        assert ok is True
        wire_resp = await asyncio.wait_for(tool_fut, timeout=2.0)
        assert wire_resp["result"]["outcome"] == "answered"
        assert wire_resp["result"]["selectedOptionIds"] == {"mode_q": ["safe"]}
        comp = await asyncio.wait_for(native.read_line(), timeout=2.0)
        assert comp is not None and comp["subtype"] == "completed"
        # 2) CallToolApproval -> on_tool_approval over real HTTP callback server
        perm_fut = asyncio.create_task(
            asyncio.to_thread(
                _post_callback,
                "CallToolApproval",
                {
                    "agentId": "sdk-cb-agent",
                    "request": {
                        "kind": "shell",
                        "toolCallId": "cb-perm-1",
                        "command": "git status",
                        "workingDirectory": str(tmp_path),
                    },
                },
            )
        )
        perm_card = await asyncio.wait_for(native.read_line(), timeout=2.0)
        assert perm_card is not None and perm_card["call_id"] == "permission:cb-perm-1"
        ok_perm = await native.answer_pending_question(
            [{"questionId": "permission:cb-perm-1", "selected": ["Approve"]}],
            expected_call_id="permission:cb-perm-1",
        )
        assert ok_perm is True
        perm_wire = await asyncio.wait_for(perm_fut, timeout=2.0)
        assert perm_wire == {"decision": {"kind": "approved"}}
    finally:
        cb_server.close()
        await native.aclose()


@pytest.mark.asyncio
async def test_bridge_death_mid_turn_cleans_up_futures_and_marks_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path / "runtime"))
    fake_client = _FakeClient(returncode=None)

    def _make_crashing_run(msg: UserMessage, opts: SendOptions) -> _FakeRun:
        # Simulate bridge process dying mid-stream
        fake_client._owned_bridge.process.returncode = 1
        return _FakeRun(
            run_id="run-crash-1",
            agent_id="sdk-agent-crash",
            stream_error=RuntimeError("cursor-sdk-bridge exited unexpectedly"),
            on_delta_cb=opts.on_delta,
        )

    fake_agent = _FakeAgent(agent_id="sdk-agent-crash", run_factory=_make_crashing_run)
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncClient,
        "launch_bridge",
        AsyncMock(return_value=fake_client),
    )
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncAgent,
        "create",
        AsyncMock(return_value=fake_agent),
    )
    session = _make_session(cursor_transport="sdk", workspace_path=str(tmp_path))
    native = CursorSdkNativeSession(session)
    adapter = CursorCliTranscriptAdapter()
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="turn-crash-1",
        main_thread_id="sdk-agent-crash",
    )
    try:
        await native.send_message("crash turn", [])
        events = await _drain_until_terminal(native, adapter, ctx)
        assert any(e.type == AgentStreamEventType.ERROR for e in events)
        assert events[-1].type == AgentStreamEventType.TURN_COMPLETED
        assert events[-1].payload["status"] == "failed"
        assert native._restart_before_send is True
    finally:
        await native.stop()


@pytest.mark.asyncio
async def test_conversation_rotation_adopt_and_discard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path / "runtime"))
    fake_client = _FakeClient()
    agents = [
        _FakeAgent(agent_id="sdk-rot-initial"),
        _FakeAgent(agent_id="sdk-rot-candidate-1"),
        _FakeAgent(agent_id="sdk-rot-candidate-2"),
    ]
    create_iter = iter(agents)
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncClient,
        "launch_bridge",
        AsyncMock(return_value=fake_client),
    )
    monkeypatch.setattr(
        cursor_sdk_mod.AsyncAgent,
        "create",
        AsyncMock(side_effect=lambda *a, **kw: next(create_iter)),
    )
    persisted: List[str] = []
    session = _make_session(cursor_transport="sdk", workspace_path=str(tmp_path))
    native = CursorSdkNativeSession(session, conversation_id_persist=persisted.append)
    try:
        await native.start()
        assert native.active_thread_id == "sdk-rot-initial"
        cand1 = await native.rotate_conversation()
        assert cand1 == "sdk-rot-candidate-1"
        await native.discard_rotated_conversation(cand1)
        assert agents[1].closed is True
        assert native.active_thread_id == "sdk-rot-initial"
        cand2 = await native.rotate_conversation()
        assert cand2 == "sdk-rot-candidate-2"
        native.adopt_rotated_conversation(cand2)
        assert native.active_thread_id == "sdk-rot-candidate-2"
        assert "sdk-rot-initial" in fake_client.unregistered_agents
        assert persisted[-1] == "sdk-rot-candidate-2"
    finally:
        await native.stop()
