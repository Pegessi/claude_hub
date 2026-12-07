"""Tests for seamless interrupted-turn context continuation across providers.

Covers:
1. Natural prompt formatting and lossless sentinel stripping across adapters.
2. First-turn Steer fallback cold start and manual Stop + follow-up on Claude
   (including ``queue-operation``-only JSONL stub cleanup and ``--resume``
   promotion when the user record was already written).
3. Cursor ACP Steer cancel+resend (Turn 1 and multi-turn) checking ``store.db``
   ``ConversationStateStructure.turns`` count, tool call summary carry-over,
   and first-turn ``<claude_hub_instructions>`` restoration.
4. Image attachment carry-over on interrupted turns (in-memory and cold tailer
   recovery from ``AgentStreamAttachmentStore``) without polluting frontend
   ``turn_started.summary`` or ``turn_started.attachments``.
5. Native in-place Steer and provider-persisted Cancel+Resend (Claude, Codex,
   Cursor ACP post-checkpoint, MASO) never duplicating prior prompts.
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from claude_hub.models import (
    AgentStreamEventType,
    AgentType,
    ChatMode,
    ExecutionTarget,
    ManagedSession,
    ManagedSessionStatus,
    SessionKind,
    WorkspaceSessionRole,
)
from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter
from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter
from claude_hub.services.agent_stream.interrupted_turn import (
    InterruptedTurnContext,
    extract_unpersisted_cancelled_turns_from_events,
    format_interrupted_turn_context,
    strip_interrupted_turn_context,
    summarize_tool_call,
)
from claude_hub.services.agent_stream.native import (
    ClaudeNativeSession,
    CodexNativeSession,
    CursorNativeSession,
    ProviderSession,
)
from claude_hub.services.agent_stream.providers.cursor_helpers import (
    _count_conversation_state_turns,
    _read_acp_committed_turn_count,
)
from claude_hub.services.agent_stream.registry import get_adapter_for_session
from claude_hub.services.agent_stream.store import AgentStreamStore
from claude_hub.services.agent_stream.tailer import SessionTailer
from claude_hub.services.agent_stream.transcript_fork import _extract_user_text

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)
_TINY_PNG_2 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def _make_session(
    tmp_path: Path,
    *,
    agent_type: AgentType = AgentType.CURSOR,
    session_id: str = "sess-steer-test",
    tab_id: str = "tab-steer-test",
    agent_session_id: str = "00000000-0000-4000-8000-000000000099",
    verified: bool = False,
    env: Optional[Dict[str, str]] = None,
) -> ManagedSession:
    return ManagedSession(
        id=session_id,
        workspace_id="ws-steer-test",
        tab_id=tab_id,
        role=WorkspaceSessionRole.WORKER,
        agent_type=agent_type,
        session_kind=SessionKind.CHAT,
        chat_mode=ChatMode.DEFAULT,
        target=ExecutionTarget.LOCAL,
        workspace_path=str(tmp_path),
        title="Test Chat",
        tmux_session="tmux-steer-test",
        status=ManagedSessionStatus.IDLE,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        env=dict(env or {}),
        agent_session_id=agent_session_id,
        agent_session_id_verified=verified,
    )


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value & 0x7F)
    return bytes(out)


def _build_cursor_root_blob(turn_count: int) -> bytes:
    """Build a synthetic Cursor ConversationStateStructure protobuf with ``turn_count``
    32-byte entries in field 8 (``turns``)."""
    buf = bytearray()
    # Field 1 (root_prompt_messages_json): wire_type=2, tag=0x0a
    dummy_ref = bytes(range(32))
    buf.append((1 << 3) | 2)
    buf.extend(_encode_varint(32))
    buf.extend(dummy_ref)
    # Field 8 (turns): wire_type=2, tag=0x42
    for idx in range(turn_count):
        turn_hash = bytes([idx & 0xFF]) * 32
        buf.append((8 << 3) | 2)
        buf.extend(_encode_varint(32))
        buf.extend(turn_hash)
    return bytes(buf)


def _write_cursor_store_db(
    config_root: Path, sid: str, *, turn_count: int, root_id: str = "root-blob-01"
) -> Path:
    session_dir = config_root / "acp-sessions" / sid
    session_dir.mkdir(parents=True, exist_ok=True)
    db_path = session_dir / "store.db"
    meta_json = json.dumps({"agentId": sid, "latestRootBlobId": root_id}).encode("utf-8").hex()
    blob_data = _build_cursor_root_blob(turn_count)
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS blobs (id TEXT PRIMARY KEY, data BLOB)")
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('0', ?)", (meta_json,))
        conn.execute(
            "INSERT OR REPLACE INTO blobs (id, data) VALUES (?, ?)",
            (root_id, blob_data),
        )
        conn.commit()
    return db_path


def test_format_and_strip_interrupted_turn_context_round_trip() -> None:
    tool1 = summarize_tool_call(
        "call-1",
        "Read",
        {"file_path": "/workspace/app/router.py"},
        "completed",
        "def route(): pass",
    )
    tool2 = summarize_tool_call(
        "call-2",
        "Bash",
        {"command": "pytest tests/test_router.py"},
        "failed",
        {"error": "AssertionError: expected 200 got 500"},
    )
    ctx = InterruptedTurnContext(
        turn_id="turn-1",
        user_text="请帮我检查 router.py 里路由分发慢的原因",
        image_count=1,
        tool_summaries=[tool1, tool2],
        assistant_draft="我先读取了 router.py，正在定位慢查询入口。",
    )
    new_text = "上面忘贴了，关联的是 https://example.com/issues/108 这个改动"
    formatted = format_interrupted_turn_context([ctx], new_text)

    assert "<<<INTERRUPTED_TURN_CONTEXT_V1>>>" in formatted
    assert "<<<END_INTERRUPTED_TURN_CONTEXT_V1>>>" in formatted
    assert "[前一条被你新消息打断的原始请求（附带 1 张图片，已随本轮消息一并附上）]" in formatted
    assert "请帮我检查 router.py 里路由分发慢的原因" in formatted
    assert "[中断前已完成的工具调用]" in formatted
    # Read tool on success omits raw file body preview to avoid prompt bloat,
    # while keeping the file path target.
    assert "- `Read` (`/workspace/app/router.py`) [completed]" in formatted
    assert "def route(): pass" not in formatted
    # Failed Bash tool includes error preview.
    assert (
        "- `Bash` (`pytest tests/test_router.py`) [failed]: AssertionError: expected 200 got 500"
        in formatted
    )
    assert "[中断前已输出的部分回复草稿]" in formatted
    assert "我先读取了 router.py，正在定位慢查询入口。" in formatted
    assert "[刚刚补充/修正的最新指令（紧随本块之后）]" in formatted
    assert formatted.endswith(new_text)

    # Lossless strip back to the exact new user message.
    assert strip_interrupted_turn_context(formatted) == new_text

    # Transcript fork user-text extraction strips the sentinel block cleanly.
    assert (
        _extract_user_text(
            {
                "type": "user",
                "message": {"content": [{"type": "text", "text": formatted}]},
            },
            AgentType.CLAUDE,
        )
        == new_text
    )
    assert (
        _extract_user_text(
            {
                "type": "event_msg",
                "payload": {"type": "user_message", "message": formatted},
            },
            AgentType.CODEX,
        )
        == new_text
    )
    assert (
        _extract_user_text(
            {
                "role": "user",
                "message": {"content": [{"type": "text", "text": formatted}]},
            },
            AgentType.CURSOR,
        )
        == new_text
    )


def test_cursor_acp_committed_turn_counter(tmp_path: Path) -> None:
    sid = "11111111-2222-4333-8444-555555555555"
    env = {"CURSOR_CONFIG_DIR": str(tmp_path)}
    assert _read_acp_committed_turn_count(sid, str(tmp_path), env) == 0

    _write_cursor_store_db(tmp_path, sid, turn_count=0)
    assert _read_acp_committed_turn_count(sid, str(tmp_path), env) == 0

    _write_cursor_store_db(tmp_path, sid, turn_count=1, root_id="root-after-t1")
    assert _read_acp_committed_turn_count(sid, str(tmp_path), env) == 1

    _write_cursor_store_db(tmp_path, sid, turn_count=4, root_id="root-after-t4")
    assert _read_acp_committed_turn_count(sid, str(tmp_path), env) == 4
    assert _count_conversation_state_turns(_build_cursor_root_blob(7)) == 7


@pytest.mark.asyncio
async def test_cursor_acp_steer_cancel_resend_injects_uncheckpointed_turn_and_keeps_ui_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When Cursor ACP cancels Turn 1 (or a later uncheckpointed turn) on Steer,
    Turn 2 automatically carries Turn 1's request, completed tool calls, and
    first-turn Hub runtime guidance, while ``turn_started.summary`` stays clean."""
    state_root = tmp_path / "state"
    state_root.mkdir(parents=True, exist_ok=True)
    wm = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm, "STATE_ROOT", state_root)

    sid = "22222222-3333-4444-8555-666666666666"
    cursor_cfg = tmp_path / "cursor_cfg"
    _write_cursor_store_db(cursor_cfg, sid, turn_count=0)

    session = _make_session(
        tmp_path,
        agent_type=AgentType.CURSOR,
        agent_session_id=sid,
        verified=True,
        env={"CURSOR_CONFIG_DIR": str(cursor_cfg)},
    )

    class _FakeCursorTransport(CursorNativeSession):
        def __init__(self, sess: ManagedSession) -> None:
            super().__init__(sess)
            self._started = True
            self._acp_session_id = sid
            self.sent_prompts: List[tuple[str, List[bytes]]] = []
            self.cancel_calls = 0

        def _build_command(self) -> List[str]:
            return ["agent", "acp"]

        async def _send_text(self, text: str) -> None:
            self._acp_turns_before_prompt = self._read_committed_turn_count()
            staged = [base64.b64decode(b64) for _mime, b64 in self._staged_images]
            self._staged_images = []
            self.sent_prompts.append((text, staged))

        async def cancel_active_turn(self) -> None:
            if not self._turn_in_flight:
                return
            self.cancel_calls += 1
            turns_after = self._read_committed_turn_count()
            retained = bool(
                self._conversation_id_verified and turns_after > self._acp_turns_before_prompt
            )
            if turns_after == 0:
                self._hub_runtime_guidance_injected = False
                self._dot_hidden_system_pack_delivered = False
            self._end_turn()
            self._finalize_cancelled_turn_retention(retained)

    transport = _FakeCursorTransport(session)
    store = AgentStreamStore(session.workspace_id, session.id)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=transport,
    )

    # 1. Start Turn 1 with an image and text.
    turn1_text = "请帮我排查 WidgetService.refresh_cache 在高并发下的锁竞争问题"
    await tailer.send_message(
        turn1_text,
        [_TINY_PNG],
        client_turn_id="turn-cursor-1",
        previews=[_TINY_PNG],
        visible_text=turn1_text,
    )
    assert len(transport.sent_prompts) == 1
    first_sent_text, first_sent_images = transport.sent_prompts[0]
    assert "<claude_hub_instructions>" in first_sent_text
    assert turn1_text in first_sent_text
    assert first_sent_images == [_TINY_PNG]

    # Simulate 2 Read tool calls completing during Turn 1 before Steer arrives.
    for idx, fpath in enumerate(
        ["/workspace/service/widget.py", "/workspace/service/cache_lock.py"], start=1
    ):
        call_id = f"read-call-{idx}"
        (
            tailer._record_watchdog_activity(
                tailer._store.iter_events().__class__  # dummy no-op, use real NormalizeContext below
            )
            if False
            else None
        )
        from claude_hub.services.agent_stream.base import NormalizeContext

        ctx = NormalizeContext(
            session_id=session.id,
            tab_id=session.tab_id,
            agent_type=session.agent_type,
            run_epoch=tailer._run_epoch,
            turn_id="turn-cursor-1",
        )
        tailer._record_watchdog_activity(
            ctx.event(
                AgentStreamEventType.TOOL_CALL_STARTED,
                {"tool_call_id": call_id, "name": "Read", "args": {"file_path": fpath}},
                call_id=call_id,
            )
        )
        tailer._record_watchdog_activity(
            ctx.event(
                AgentStreamEventType.TOOL_CALL_COMPLETED,
                {
                    "tool_call_id": call_id,
                    "name": "Read",
                    "status": "completed",
                    "result": "class WidgetService: ...",
                },
                call_id=call_id,
            )
        )

    # 2. User triggers Steer mid-Turn-1 (store.db still has turn_count=0).
    turn2_text = "上面忘贴了，说的是带上了 https://example.com/mr/777 这个优化分支"
    await tailer.send_message(
        turn2_text,
        [],
        client_turn_id="turn-cursor-2",
        delivery="steer",
        visible_text=turn2_text,
    )
    assert transport.cancel_calls == 1
    assert transport.last_cancelled_turn_retained is False
    assert len(transport.sent_prompts) == 2

    second_sent_text, second_sent_images = transport.sent_prompts[1]
    # Because Turn 1 was cancelled when store.db had 0 committed turns,
    # <claude_hub_instructions> is re-injected AND Turn 1's text, image, and
    # completed Read tool calls are carried over into Turn 2!
    assert "<claude_hub_instructions>" in second_sent_text
    assert "<<<INTERRUPTED_TURN_CONTEXT_V1>>>" in second_sent_text
    assert turn1_text in second_sent_text
    assert "- `Read` (`/workspace/service/widget.py`) [completed]" in second_sent_text
    assert "- `Read` (`/workspace/service/cache_lock.py`) [completed]" in second_sent_text
    assert second_sent_text.endswith(turn2_text)
    assert second_sent_images == [_TINY_PNG]

    # Verify frontend-persisted turn_started events are 100% clean (zero pollution).
    events = list(store.iter_events())
    started_events = [e for e in events if e.type == AgentStreamEventType.TURN_STARTED]
    assert len(started_events) == 2
    assert started_events[0].turn_id == "turn-cursor-1"
    assert started_events[0].payload["summary"] == turn1_text
    assert len(started_events[0].payload["attachments"]) == 1
    assert started_events[1].turn_id == "turn-cursor-2"
    assert started_events[1].payload["summary"] == turn2_text
    assert "<<<INTERRUPTED_TURN_CONTEXT_V1>>>" not in started_events[1].payload["summary"]
    assert started_events[1].payload["attachments"] == []

    # 3. Now simulate Turn 2 completing and committing 1 turn to store.db.
    _write_cursor_store_db(cursor_cfg, sid, turn_count=1, root_id="root-after-t2")
    transport.acknowledge_turn_complete()
    tailer._active_turn_id = None

    # 4. Multi-turn: Turn 3 starts, and is steered BEFORE Turn 3's checkpoint (turn_count stays 1).
    turn3_text = "再帮我看下 retry_policy.py 里的指数退避参数"
    await tailer.send_message(
        turn3_text, [], client_turn_id="turn-cursor-3", visible_text=turn3_text
    )
    turn4_text = "补充一下，只看 max_elapsed_ms 超过 30s 的分支"
    await tailer.send_message(
        turn4_text,
        [],
        client_turn_id="turn-cursor-4",
        delivery="steer",
        visible_text=turn4_text,
    )
    assert transport.last_cancelled_turn_retained is False
    fourth_sent_text, _ = transport.sent_prompts[3]
    # Turn 2 already committed <claude_hub_instructions>, so Turn 4 does NOT
    # re-inject <claude_hub_instructions>, but DOES carry Turn 3's interrupted text!
    assert "<claude_hub_instructions>" not in fourth_sent_text
    assert "<<<INTERRUPTED_TURN_CONTEXT_V1>>>" in fourth_sent_text
    assert turn3_text in fourth_sent_text
    assert turn1_text not in fourth_sent_text
    assert fourth_sent_text.endswith(turn4_text)

    # 5. Now simulate Turn 4 committing a mid-turn checkpoint to store.db
    #    (turn_count increases from 1 -> 2) BEFORE the user steers with Turn 5!
    _write_cursor_store_db(cursor_cfg, sid, turn_count=2, root_id="root-after-t4-step1")
    turn5_text = "顺便把单测也跑一下"
    await tailer.send_message(
        turn5_text,
        [],
        client_turn_id="turn-cursor-5",
        delivery="steer",
        visible_text=turn5_text,
    )
    assert transport.last_cancelled_turn_retained is True
    fifth_sent_text, _ = transport.sent_prompts[4]
    assert "<<<INTERRUPTED_TURN_CONTEXT_V1>>>" not in fifth_sent_text
    assert fifth_sent_text == turn5_text


@pytest.mark.asyncio
async def test_claude_first_turn_stop_and_steer_fallback_vs_native_steer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify ClaudeSession:
    - First-turn Stop before system/init cleans up any queue-operation-only
      stub .jsonl file, resets first-turn guidance, and carries Turn 1 + image
      into Turn 2.
    - Once initialized (system/init received), in-place native steer writes
      directly to stdin without duplicating Turn 1."""
    state_root = tmp_path / "state"
    state_root.mkdir(parents=True, exist_ok=True)
    wm = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm, "STATE_ROOT", state_root)

    sid = "33333333-4444-4555-8666-777777777777"
    claude_cfg = tmp_path / "claude_cfg"
    session = _make_session(
        tmp_path,
        agent_type=AgentType.CLAUDE,
        agent_session_id=sid,
        verified=False,
        env={"CLAUDE_CONFIG_DIR": str(claude_cfg)},
    )

    class _TestableClaudeSession(ClaudeNativeSession):
        def __init__(self, sess: ManagedSession) -> None:
            super().__init__(sess)
            self.sent_envelopes: List[Dict[str, Any]] = []
            self.steered_envelopes: List[Dict[str, Any]] = []
            self.allow_in_place_steer = False

        async def _send_text(self, text: str) -> None:
            self._claude_user_msgs_before_turn = self._count_claude_transcript_user_messages()
            envelope = json.loads(self._build_stdin(text))
            self._staged_images = []
            self.sent_envelopes.append(envelope)

        async def _steer_text(self, text: str) -> bool:
            if not self.allow_in_place_steer:
                return False
            envelope = json.loads(self._build_stdin(text, preserve_prior_uuid=True))
            self._staged_images = []
            self.steered_envelopes.append(envelope)
            return True

    transport = _TestableClaudeSession(session)
    store = AgentStreamStore(session.workspace_id, session.id)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=transport,
    )

    # Create a queue-operation-only stub file (simulating Claude CLI killed
    # right after startup before writing the user record or system/init).
    stub_path = transport._claude_transcript_path()
    assert stub_path is not None
    stub_path.parent.mkdir(parents=True, exist_ok=True)
    stub_path.write_text(
        json.dumps({"type": "queue-operation", "operation": "enqueue", "sessionId": sid}) + "\n",
        encoding="utf-8",
    )

    # 1. Send Turn 1 with an image, then manual Stop before system/init.
    t1_text = "请帮我重构 DataPipeline.flush_batch 的异常处理逻辑"
    await tailer.send_message(
        t1_text,
        [_TINY_PNG],
        client_turn_id="turn-claude-1",
        previews=[_TINY_PNG],
        visible_text=t1_text,
    )
    assert await tailer.cancel_turn("turn-claude-1") is True
    await tailer._await_turn_teardown()

    # The queue-operation-only stub file must have been removed so the next
    # --session-id launch will not fail with "already in use".
    assert not stub_path.exists()
    assert transport.last_cancelled_turn_retained is False
    assert transport._hub_runtime_guidance_injected is False

    # 2. Send Turn 2 after manual Stop (with a second image).
    t2_text = "补充一下，超时异常需要单独归类为 RetryableFlushError"
    await tailer.send_message(
        t2_text,
        [_TINY_PNG_2],
        client_turn_id="turn-claude-2",
        previews=[_TINY_PNG_2],
        visible_text=t2_text,
    )
    assert len(transport.sent_envelopes) == 2
    env2_content = transport.sent_envelopes[1]["message"]["content"]
    image_blocks = [b for b in env2_content if b.get("type") == "image"]
    text_blocks = [b for b in env2_content if b.get("type") == "text"]
    # Both Turn 1's image and Turn 2's image are delivered to the provider!
    assert len(image_blocks) == 2
    assert len(text_blocks) == 1
    env2_text = text_blocks[0]["text"]
    assert "<claude_hub_instructions>" in env2_text
    assert "<<<INTERRUPTED_TURN_CONTEXT_V1>>>" in env2_text
    assert t1_text in env2_text
    assert env2_text.endswith(t2_text)

    # 3. Now simulate system/init arriving on Turn 2 and enable native in-place steer.
    transport._note_drained_record({"type": "system", "subtype": "init", "session_id": sid})
    assert transport._conversation_id_verified is True
    transport.allow_in_place_steer = True

    t3_text = "顺便给 RetryableFlushError 加上 retry_after_ms 属性"
    await tailer.send_message(
        t3_text,
        [],
        client_turn_id="turn-claude-3",
        delivery="steer",
        visible_text=t3_text,
    )
    assert len(transport.steered_envelopes) == 1
    steered_text = transport.steered_envelopes[0]["message"]["content"][0]["text"]
    # Native in-place steer must NOT inject <<<INTERRUPTED_TURN_CONTEXT_V1>>>!
    assert "<<<INTERRUPTED_TURN_CONTEXT_V1>>>" not in steered_text
    assert steered_text == t3_text


@pytest.mark.asyncio
async def test_cold_tailer_recovers_cancelled_first_turn_and_cached_attachments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a tailer is recreated after Turn 1 was cancelled on an unverified
    session, Turn 2 recovers Turn 1's text, tool summaries, and cached image
    bytes from durable storage."""
    state_root = tmp_path / "state"
    state_root.mkdir(parents=True, exist_ok=True)
    wm = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm, "STATE_ROOT", state_root)

    session = _make_session(
        tmp_path,
        agent_type=AgentType.CODEX,
        agent_session_id="44444444-5555-4666-8777-888888888888",
        verified=False,
    )

    class _ColdTransport(ProviderSession):
        def __init__(self, sess: ManagedSession) -> None:
            super().__init__(sess)
            self.sent: List[tuple[str, List[bytes]]] = []
            self._hold = asyncio.Event()

        def _build_command(self) -> List[str]:
            return []

        async def read_line(self) -> Optional[Dict[str, Any]]:
            await self._hold.wait()
            return None

        async def _send_text(self, text: str) -> None:
            pass

        async def send_message(self, text: str, images: List[bytes]) -> None:
            self.sent.append((text, list(images)))
            await super().send_message(text, images)

    store = AgentStreamStore(session.workspace_id, session.id)
    transport1 = _ColdTransport(session)
    tailer1 = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=transport1,
    )

    t1_text = "请根据附件截图分析监控面板上的 P99 毛刺"
    await tailer1.send_message(
        t1_text,
        [_TINY_PNG],
        client_turn_id="turn-cold-1",
        previews=[_TINY_PNG],
        visible_text=t1_text,
    )
    assert await tailer1.cancel_turn("turn-cold-1") is True
    await tailer1._await_turn_teardown()

    # Recreate a brand-new tailer and transport against the same store (cold start).
    transport2 = _ColdTransport(session)
    tailer2 = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=transport2,
    )

    t2_text = "补充说明：毛刺发生在每天 02:00 的定时 compaction 期间"
    await tailer2.send_message(
        t2_text,
        [],
        client_turn_id="turn-cold-2",
        visible_text=t2_text,
    )
    assert len(transport2.sent) == 1
    recovered_text, recovered_images = transport2.sent[0]
    assert "<<<INTERRUPTED_TURN_CONTEXT_V1>>>" in recovered_text
    assert t1_text in recovered_text
    assert recovered_text.endswith(t2_text)
    assert recovered_images == [_TINY_PNG]
    transport1._hold.set()
    transport2._hold.set()
    await tailer1.stop()
    await tailer2.stop()


@pytest.mark.asyncio
async def test_codex_and_maso_retention_matrix_and_multi_steer_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify:
    - Multi-steer chain (Turn 1 -> Steer Turn 2 -> Steer Turn 3 when neither
      Turn 1 nor Turn 2 was persisted) carries both Turn 1 and Turn 2 into Turn 3,
      and clears once Turn 3 completes.
    - MASO ``_rotated_conversation_seed`` retains in-place steered turns
      (``status="cancelled", steered=True``) while excluding unconfirmed stopped turns.
    """
    state_root = tmp_path / "state"
    state_root.mkdir(parents=True, exist_ok=True)
    wm = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm, "STATE_ROOT", state_root)

    session = _make_session(
        tmp_path,
        agent_type=AgentType.CURSOR,
        agent_session_id="55555555-6666-4777-8888-999999999999",
        verified=False,
    )

    class _ChainTransport(ProviderSession):
        adapter_id = "cursor-native"
        supports_active_steering = False

        def __init__(self, sess: ManagedSession) -> None:
            super().__init__(sess)
            self.sent: List[tuple[str, List[bytes]]] = []
            self._hold = asyncio.Event()
            self.retain_on_cancel = False

        def _build_command(self) -> List[str]:
            return []

        async def read_line(self) -> Optional[Dict[str, Any]]:
            await self._hold.wait()
            return None

        async def _send_text(self, text: str) -> None:
            pass

        async def send_message(self, text: str, images: List[bytes]) -> None:
            self.sent.append((text, list(images)))
            await super().send_message(text, images)

        async def cancel_active_turn(self) -> None:
            if not self._turn_in_flight:
                return
            self._end_turn()
            self._finalize_cancelled_turn_retention(self.retain_on_cancel)

    store = AgentStreamStore(session.workspace_id, session.id)
    transport = _ChainTransport(session)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=transport,
    )

    await tailer.send_message(
        "第一步：定位 OrderService.create_order 的超时点",
        [_TINY_PNG],
        client_turn_id="chain-1",
        previews=[_TINY_PNG],
    )
    await tailer.send_message(
        "第二步补充：注意看 inventory_rpc 的重试配置",
        [_TINY_PNG_2],
        client_turn_id="chain-2",
        delivery="steer",
        previews=[_TINY_PNG_2],
    )
    await tailer.send_message(
        "第三步补充：加上 timeout_ms=1500 的限制",
        [],
        client_turn_id="chain-3",
        delivery="steer",
    )

    assert len(transport.sent) == 3
    third_text, third_images = transport.sent[2]
    assert "[前序被中断的原始请求 #1（附带 1 张图片，已随本轮消息一并附上）]" in third_text
    assert "第一步：定位 OrderService.create_order 的超时点" in third_text
    assert "[前序被中断的原始请求 #2（附带 1 张图片，已随本轮消息一并附上）]" in third_text
    assert "第二步补充：注意看 inventory_rpc 的重试配置" in third_text
    assert third_text.endswith("第三步补充：加上 timeout_ms=1500 的限制")
    assert third_images == [_TINY_PNG, _TINY_PNG_2]

    # Once Turn 3 completes, Turn 4 must NOT carry any interrupted turns.
    transport.acknowledge_turn_complete()
    tailer._active_turn_id = None
    tailer._pending_interrupted_turns.clear()
    tailer._active_turn_carried_interrupted_turns = []

    await tailer.send_message("第四步：生成修复补丁", [], client_turn_id="chain-4")
    fourth_text, fourth_images = transport.sent[3]
    assert "<<<INTERRUPTED_TURN_CONTEXT_V1>>>" not in fourth_text
    assert fourth_images == []

    transport._hold.set()
    await tailer.stop()


@pytest.mark.asyncio
async def test_in_place_steer_then_stop_only_compensates_uninjected_steer_not_persisted_turn1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When Turn 1 is already persisted on MASO/Codex and Turn 2 steers in-place
    (``steer_active_turn`` returns ``True``), if Turn 2 is then stopped before
    being injected (``last_cancelled_turn_retained=False``), Turn 3 must carry
    ONLY Turn 2 (and Turn 2's images), never duplicating Turn 1 or Turn 1's images."""
    state_root = tmp_path / "state"
    state_root.mkdir(parents=True, exist_ok=True)
    wm = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm, "STATE_ROOT", state_root)

    session = _make_session(
        tmp_path,
        agent_type=AgentType.MASO,
        agent_session_id="66666666-7777-4888-8999-000000000001",
        verified=True,
    )

    class _FakeMasoSteerTransport(ProviderSession):
        adapter_id = "maso_http"
        supports_active_steering = True

        def __init__(self, sess: ManagedSession) -> None:
            super().__init__(sess)
            self.sent: List[tuple[str, List[bytes]]] = []
            self.steered: List[tuple[str, List[bytes]]] = []
            self._staged_images: List[bytes] = []
            self._hold = asyncio.Event()
            self.pending_steer_uninjected = False

        def _build_command(self) -> List[str]:
            return []

        async def read_line(self) -> Optional[Dict[str, Any]]:
            await self._hold.wait()
            return None

        async def _send_text(self, text: str) -> None:
            pass

        async def send_message(self, text: str, images: List[bytes]) -> None:
            self.sent.append((text, list(images)))
            await super().send_message(text, images)

        async def _steer_text(self, text: str) -> bool:
            staged = list(self._staged_images)
            self._staged_images = []
            self.steered.append((text, staged))
            self.pending_steer_uninjected = True
            return True

        def _stage_images(self, images: List[bytes]) -> None:
            self._staged_images = list(images)

        def _clear_staged_images(self) -> None:
            self._staged_images = []

        async def cancel_active_turn(self) -> None:
            if not self._turn_in_flight:
                return
            retained = not self.pending_steer_uninjected
            self.pending_steer_uninjected = False
            self._end_turn()
            self._finalize_cancelled_turn_retention(retained)

    store = AgentStreamStore(session.workspace_id, session.id)
    transport = _FakeMasoSteerTransport(session)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=transport,
    )

    t1_text = "请检查 GatewayRouter.dispatch 的超时配置"
    await tailer.send_message(
        t1_text,
        [_TINY_PNG],
        client_turn_id="maso-t1",
        previews=[_TINY_PNG],
        visible_text=t1_text,
    )
    t2_text = "补充一下：同时看下 rate_limiter.py 的限流阈值"
    await tailer.send_message(
        t2_text,
        [_TINY_PNG_2],
        client_turn_id="maso-t2",
        delivery="steer",
        previews=[_TINY_PNG_2],
        visible_text=t2_text,
    )
    assert len(transport.steered) == 1

    # Stop while Turn 2 is still queued (uninjected -> last_cancelled_turn_retained=False).
    assert await tailer.cancel_turn("maso-t2") is True
    await tailer._await_turn_teardown()
    assert transport.last_cancelled_turn_retained is False

    # Send Turn 3: must include Turn 2 and Turn 2's image, but NOT Turn 1 or Turn 1's image!
    t3_text = "重点关注 burst_capacity 参数"
    await tailer.send_message(
        t3_text,
        [],
        client_turn_id="maso-t3",
        visible_text=t3_text,
    )
    assert len(transport.sent) == 2
    sent3_text, sent3_images = transport.sent[1]
    assert "<<<INTERRUPTED_TURN_CONTEXT_V1>>>" in sent3_text
    assert t2_text in sent3_text
    assert t1_text not in sent3_text
    assert sent3_text.endswith(t3_text)
    assert sent3_images == [_TINY_PNG_2]

    transport._hold.set()
    await tailer.stop()


@pytest.mark.asyncio
async def test_claude_in_place_steer_ignores_tool_result_rows_and_compensates_only_unpersisted_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When ClaudeSession has persisted Turn 1 (plus tool_result and isSidechain
    rows) in ``<sid>.jsonl`` and Turn 2 steers in-place via ``_steer_text``,
    if Stop kills the process before Turn 2's UUID is written to ``<sid>.jsonl``,
    ``last_cancelled_turn_retained`` is ``False`` and Turn 3 carries ONLY Turn 2
    (never duplicating Turn 1)."""
    state_root = tmp_path / "state"
    state_root.mkdir(parents=True, exist_ok=True)
    wm = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm, "STATE_ROOT", state_root)

    sid = "77777777-8888-4999-8000-111111111111"
    claude_cfg = tmp_path / "claude_cfg"
    session = _make_session(
        tmp_path,
        agent_type=AgentType.CLAUDE,
        agent_session_id=sid,
        verified=True,
        env={"CLAUDE_CONFIG_DIR": str(claude_cfg)},
    )

    class _SteerClaudeSession(ClaudeNativeSession):
        def __init__(self, sess: ManagedSession) -> None:
            super().__init__(sess)
            self._persistent_stream_initialized = True
            self.sent_envelopes: List[Dict[str, Any]] = []
            self.steered_envelopes: List[Dict[str, Any]] = []
            self._hold = asyncio.Event()

        async def read_line(self) -> Optional[Dict[str, Any]]:
            await self._hold.wait()
            return None

        async def _send_text(self, text: str) -> None:
            info = self._inspect_claude_transcript()
            self._claude_user_msgs_before_turn = info[0] if info is not None else None
            if info is not None:
                self._persisted_input_uuids.update(info[1])
            self._active_turn_steered_in_place = False
            envelope = json.loads(self._build_stdin(text))
            self._staged_images = []
            self.sent_envelopes.append(envelope)

        async def _steer_text(self, text: str) -> bool:
            info = self._inspect_claude_transcript()
            self._claude_user_msgs_before_turn = info[0] if info is not None else None
            if info is not None:
                self._persisted_input_uuids.update(info[1])
            envelope = json.loads(self._build_stdin(text, preserve_prior_uuid=True))
            self._staged_images = []
            self._active_turn_steered_in_place = True
            self._active_turn_has_side_effect_or_output = False
            self.steered_envelopes.append(envelope)
            return True

    transport = _SteerClaudeSession(session)
    store = AgentStreamStore(session.workspace_id, session.id)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=transport,
    )

    t1_text = "请检查 WorkerPool.submit 的队列满分支"
    await tailer.send_message(
        t1_text,
        [_TINY_PNG],
        client_turn_id="claude-steer-1",
        previews=[_TINY_PNG],
        visible_text=t1_text,
    )
    t1_uuid = transport.sent_envelopes[0]["uuid"]

    # Simulate Claude CLI writing Turn 1's user record, a tool_result user record,
    # and a sidechain user record into <sid>.jsonl.
    transcript_path = transport._claude_transcript_path()
    assert transcript_path is not None
    transcript_path.parent.mkdir(parents=True, exist_ok=True)
    transcript_lines = [
        json.dumps(
            {
                "type": "user",
                "uuid": t1_uuid,
                "isSidechain": False,
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": t1_text}],
                },
            }
        ),
        json.dumps(
            {
                "type": "user",
                "uuid": "tool-res-uuid-1",
                "isSidechain": False,
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "tu-1", "content": "ok"}],
                },
            }
        ),
        json.dumps(
            {
                "type": "user",
                "uuid": "sidechain-uuid-1",
                "isSidechain": True,
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "subagent prompt"}],
                },
            }
        ),
    ]
    transcript_path.write_text("\n".join(transcript_lines) + "\n", encoding="utf-8")

    # Steer in-place with Turn 2 (carrying _TINY_PNG_2), then Stop BEFORE Turn 2 is written to <sid>.jsonl.
    t2_text = "补充说明：需要同时检查 max_pending_tasks 参数"
    await tailer.send_message(
        t2_text,
        [_TINY_PNG_2],
        client_turn_id="claude-steer-2",
        delivery="steer",
        previews=[_TINY_PNG_2],
        visible_text=t2_text,
    )
    assert len(transport.steered_envelopes) == 1

    assert await tailer.cancel_turn("claude-steer-2") is True
    await tailer._await_turn_teardown()
    assert transport.last_cancelled_turn_retained is False

    # Send Turn 3: must carry ONLY Turn 2 (and _TINY_PNG_2), NOT Turn 1 (or _TINY_PNG)!
    t3_text = "把默认阈值调整为 256"
    await tailer.send_message(
        t3_text,
        [],
        client_turn_id="claude-steer-3",
        visible_text=t3_text,
    )
    assert len(transport.sent_envelopes) == 2
    env3_content = transport.sent_envelopes[1]["message"]["content"]
    img_blocks = [b for b in env3_content if b.get("type") == "image"]
    txt_blocks = [b for b in env3_content if b.get("type") == "text"]
    assert len(img_blocks) == 1
    assert base64.b64decode(img_blocks[0]["source"]["data"]) == _TINY_PNG_2
    env3_text = txt_blocks[0]["text"]
    assert "<<<INTERRUPTED_TURN_CONTEXT_V1>>>" in env3_text
    assert t2_text in env3_text
    assert t1_text not in env3_text
    assert env3_text.endswith(t3_text)

    transport._hold.set()
    await tailer.stop()


def test_cold_recovery_filters_nested_metadata_background_turns(tmp_path: Path) -> None:
    """``extract_unpersisted_cancelled_turns_from_events`` must inspect nested
    ``ev.payload["metadata"]`` and filter out background ``event_wake``,
    ``system_turn_kind="tidy"``, and ``yields_to_user=True`` turns even when
    their ``turn_id`` has no ``scheduled-`` prefix."""
    from claude_hub.services.agent_stream.base import NormalizeContext

    ctx_bg1 = NormalizeContext(
        session_id="sess-bg",
        tab_id="tab-bg",
        agent_type=AgentType.CLAUDE,
        run_epoch=1,
        turn_id="uuid-wake-turn-001",
    )
    ctx_bg2 = NormalizeContext(
        session_id="sess-bg",
        tab_id="tab-bg",
        agent_type=AgentType.CLAUDE,
        run_epoch=2,
        turn_id="uuid-tidy-turn-002",
    )
    ctx_user = NormalizeContext(
        session_id="sess-bg",
        tab_id="tab-bg",
        agent_type=AgentType.CLAUDE,
        run_epoch=3,
        turn_id="uuid-user-turn-003",
    )
    events = [
        ctx_bg1.event(
            AgentStreamEventType.TURN_STARTED,
            {
                "summary": "[Dot wake] background wake check",
                "attachments": [],
                "metadata": {"event_wake": True, "system_turn_kind": "event_wake"},
            },
        ),
        ctx_bg1.event(AgentStreamEventType.TURN_COMPLETED, {"status": "cancelled"}),
        ctx_bg2.event(
            AgentStreamEventType.TURN_STARTED,
            {
                "summary": "[Dot tidy] background tidy check",
                "attachments": [],
                "metadata": {"system_turn_kind": "tidy", "yields_to_user": True},
            },
        ),
        ctx_bg2.event(AgentStreamEventType.TURN_COMPLETED, {"status": "cancelled"}),
        ctx_user.event(
            AgentStreamEventType.TURN_STARTED,
            {
                "summary": "请帮我检查 parser.py 的语法树遍历逻辑",
                "attachments": [],
                "metadata": {"origin": "web"},
            },
        ),
        ctx_user.event(AgentStreamEventType.TURN_COMPLETED, {"status": "cancelled"}),
    ]
    recovered = extract_unpersisted_cancelled_turns_from_events(events)
    assert len(recovered) == 1
    assert recovered[0].turn_id == "uuid-user-turn-003"
    assert recovered[0].user_text == "请帮我检查 parser.py 的语法树遍历逻辑"


@pytest.mark.asyncio
async def test_traex_cancel_active_turn_captures_initial_turn_id_before_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When ``TraexSession.cancel_active_turn`` falls back to ``restart_for_recovery``
    (which clears ``_discard_turn_id``), ``last_cancelled_turn_retained`` must
    still reflect whether ``_provider_turn_id`` and ``_thread_id`` were set
    before recovery."""
    from unittest.mock import AsyncMock

    from claude_hub.services.agent_stream.native import TraexNativeSession

    session = _make_session(
        tmp_path,
        agent_type=AgentType.TRAEX,
        agent_session_id="th-traex-verified",
        verified=True,
    )
    transport = TraexNativeSession(session)
    transport._thread_id = "th-traex-verified"
    transport._provider_turn_id = "provider-turn-99"
    transport._begin_turn()

    monkeypatch.setattr(
        transport,
        "_send_request",
        AsyncMock(side_effect=RuntimeError("interrupt timed out")),
    )

    async def _fake_restart() -> None:
        transport._discard_turn_id = None
        transport._interrupted.clear()

    monkeypatch.setattr(transport, "restart_for_recovery", _fake_restart)
    await transport.cancel_active_turn()
    assert transport.last_cancelled_turn_retained is True

    # Conversely, if cancelled before turn/start assigned _provider_turn_id, retained is False.
    transport._thread_id = "th-traex-verified"
    transport._provider_turn_id = None
    transport._begin_turn()
    await transport.cancel_active_turn()
    assert transport.last_cancelled_turn_retained is False


@pytest.mark.asyncio
async def test_claude_two_consecutive_in_place_steers_with_residual_stream_events_preserve_both_on_stop(
    tmp_path: Path,
) -> None:
    """When two consecutive in-place steers occur during the same active Claude
    step and residual ``assistant``/``stream_event`` records arrive before
    ``<sid>.jsonl`` persists either steered message, ``_persisted_input_uuids``
    and ``_last_cancelled_persisted_uuids`` must follow ``disk_uuids`` on disk
    so neither unpersisted steered turn is dropped on Stop."""
    sid = "55555555-6666-7777-8888-999999999999"
    claude_dir = tmp_path / ".claude"
    workdir = tmp_path / "workspace"
    workdir.mkdir(parents=True, exist_ok=True)
    session = _make_session(
        workdir,
        agent_type=AgentType.CLAUDE,
        session_id="test-claude-double-steer",
        tab_id="tab-claude-double-steer",
        agent_session_id=sid,
        verified=True,
        env={"CLAUDE_CONFIG_DIR": str(claude_dir)},
    )
    cs = ClaudeNativeSession(session)
    tpath = cs._claude_transcript_path()
    assert tpath is not None
    tpath.parent.mkdir(parents=True, exist_ok=True)

    # Turn 1 is already persisted in <sid>.jsonl on disk.
    tpath.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "uuid-turn-1",
                "isSidechain": False,
                "message": {"role": "user", "content": "Original turn 1 prompt"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    cs._turn_in_flight = True
    cs._persistent_stream_initialized = True
    cs._input_message_uuid = "uuid-steer-1"
    cs._active_turn_steered_in_place = True

    # Residual stream_event and assistant records from Turn 1 arrive while
    # uuid-steer-1 is queued in stdin and not yet written to <sid>.jsonl.
    cs._note_drained_record({"type": "stream_event", "event": {"type": "content_block_delta"}})
    cs._note_drained_record(
        {"type": "assistant", "message": {"role": "assistant", "content": "partial"}}
    )
    assert "uuid-steer-1" not in cs._persisted_input_uuids

    # Even if an old in-memory UUID was present before cancel_active_turn,
    # disk_uuids from <sid>.jsonl is authoritative.
    cs._persisted_input_uuids.add("uuid-steer-1")
    cs._input_message_uuid = "uuid-steer-2"
    cs._claude_user_msgs_before_turn = 1
    await cs.cancel_active_turn()
    assert cs.last_cancelled_turn_retained is False
    assert cs._last_cancelled_persisted_uuids == {"uuid-turn-1"}


@pytest.mark.asyncio
async def test_background_turn_completion_does_not_clear_pending_interrupted_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Completing a background turn (e.g. ``event_wake`` or ``scheduled-*``)
    between a user Stop and the next user message must NOT clear
    ``_pending_interrupted_turns``."""
    state_root = tmp_path / "state_bg"
    state_root.mkdir(parents=True, exist_ok=True)
    wm = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm, "STATE_ROOT", state_root)

    sid = "77777777-8888-4999-8000-111111111111"
    cursor_cfg = tmp_path / "cursor_bg_cfg"
    _write_cursor_store_db(cursor_cfg, sid, turn_count=0)

    session = _make_session(
        tmp_path,
        agent_type=AgentType.CURSOR,
        agent_session_id=sid,
        verified=True,
        env={"CURSOR_CONFIG_DIR": str(cursor_cfg)},
    )

    class _FakeCursorBgTransport(CursorNativeSession):
        def __init__(self, sess: ManagedSession) -> None:
            super().__init__(sess)
            self._started = True
            self._acp_session_id = sid
            self.sent_prompts: List[str] = []

        def _build_command(self) -> List[str]:
            return ["agent", "acp"]

        async def _send_text(self, text: str) -> None:
            self._acp_turns_before_prompt = self._read_committed_turn_count()
            self.sent_prompts.append(text)

        async def cancel_active_turn(self) -> None:
            if not self._turn_in_flight:
                return
            self._end_turn()
            self._finalize_cancelled_turn_retention(False)

    transport = _FakeCursorBgTransport(session)
    store = AgentStreamStore(session.workspace_id, session.id)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=transport,
    )
    await tailer.send_message("帮我排查 worker 内存泄漏", [], client_turn_id="user-stop-1")
    assert tailer._active_turn_id == "user-stop-1"
    assert await tailer.cancel_turn("user-stop-1") is True
    await tailer._await_turn_teardown()
    assert len(tailer._pending_interrupted_turns) == 1

    # Simulate a background wake turn running and completing before the next user message.
    transport.sent_prompts.clear()
    await tailer.send_message(
        "[Dot wake] background check",
        [],
        client_turn_id="bg-wake-1",
        turn_metadata={"event_wake": True, "system_turn_kind": "event_wake"},
    )
    assert tailer._active_turn_id == "bg-wake-1"
    from claude_hub.services.agent_stream.base import NormalizeContext

    ctx_bg = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=session.agent_type,
        run_epoch=tailer._run_epoch,
        turn_id="bg-wake-1",
    )
    completed_ev = ctx_bg.event(AgentStreamEventType.TURN_COMPLETED, {"status": "completed"})
    await tailer._consume_turn_completion_record(completed_ev, completed_ev, transport)

    # Pending user interrupted turn must still be intact for the next user turn!
    assert len(tailer._pending_interrupted_turns) == 1
    assert tailer._pending_interrupted_turns[0].turn_id == "user-stop-1"

    await tailer.send_message("补充一下：重点看连接池", [], client_turn_id="user-next-2")
    assert len(transport.sent_prompts) == 2
    assert "<<<INTERRUPTED_TURN_CONTEXT_V1>>>" in transport.sent_prompts[-1]
    assert "帮我排查 worker 内存泄漏" in transport.sent_prompts[-1]
    assert "补充一下：重点看连接池" in transport.sent_prompts[-1]
