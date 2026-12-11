"""Tests for native provider transports (Claude / Codex / Cursor).

Phase 1 covers the Claude stream-json delta normalization. Phase 3 adds Codex
app-server and Cursor stream-json parsing.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from pytest import MonkeyPatch

import claude_hub.services.agent_stream.native as native_module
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
from claude_hub.services.agent_stream.base import NormalizeContext
from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter
from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter
from claude_hub.services.agent_stream.cursor_cli_transcript import (
    CursorCliTranscriptAdapter,
)
from claude_hub.services.agent_stream.native import (
    HUB_RUNTIME_GUIDANCE,
    QUESTION_PROTOCOL_GUIDANCE,
    ClaudeNativeSession,
    CodexNativeSession,
    CursorNativeSession,
    TraexNativeSession,
    create_native_session,
    parse_ask_question_response,
    strip_hub_runtime_guidance,
    strip_image_attachment_guidance,
    strip_question_protocol_guidance,
    wrap_hub_runtime_guidance,
    wrap_image_attachment_guidance,
    wrap_question_protocol_guidance,
)
from claude_hub.services.agent_stream.provider_network import (
    ProbeResult,
    ProviderNetworkSelector,
)


def _session(agent_type: AgentType = AgentType.CLAUDE) -> ManagedSession:
    return ManagedSession(
        id="sess-1",
        workspace_id="ws-1",
        tab_id="tab-1",
        role=WorkspaceSessionRole.WORKER,
        agent_type=agent_type,
        status=ManagedSessionStatus.IDLE,
        title="test",
        workspace_path="/tmp",
        tmux_session="tmux-1",
        target=ExecutionTarget.LOCAL,
        solo_mode=False,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )


def _ctx() -> NormalizeContext:
    return NormalizeContext(
        session_id="sess-1",
        tab_id="tab-1",
        agent_type=AgentType.CLAUDE,
        run_epoch=1,
    )


# ── Child resource ownership ────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_type", [CodexNativeSession, TraexNativeSession])
async def test_child_completion_keeps_parent_image_files(tmp_path, transport_type) -> None:
    transport = transport_type(_session(AgentType.CODEX))
    transport._thread_id = "parent-thread"
    image = tmp_path / "inflight.png"
    image.write_bytes(b"image")
    transport._inflight_images = [image]
    for thread in ("child-thread", "parent-thread"):
        record = {
            "method": "turn/completed",
            "params": {"threadId": thread, "turn": {"id": thread}},
        }
        await transport._handle_notification(record)
        assert await transport.read_line() == record
        assert image.exists() == (thread == "child-thread")


# ── factory ─────────────────────────────────────────────────────────────────


def test_create_native_session_returns_correct_type() -> None:
    assert isinstance(create_native_session(_session(AgentType.CLAUDE)), ClaudeNativeSession)
    assert isinstance(create_native_session(_session(AgentType.CODEX)), CodexNativeSession)
    assert isinstance(create_native_session(_session(AgentType.CURSOR)), CursorNativeSession)


def test_create_native_session_rejects_terminal() -> None:
    with pytest.raises(ValueError):
        create_native_session(_session(AgentType.TERMINAL))


def test_claude_plan_mode_uses_permission_mode_without_permission_bypass() -> None:
    session = _session(AgentType.CLAUDE).model_copy(
        update={"chat_mode": ChatMode.PLAN, "solo_mode": True}
    )

    command = ClaudeNativeSession(session)._build_command()

    assert command[-2:] == ["--permission-mode", "plan"]
    assert "--dangerously-skip-permissions" not in command


def test_cursor_plan_mode_omits_yolo_and_runs_acp() -> None:
    session = _session(AgentType.CURSOR).model_copy(
        update={"chat_mode": ChatMode.PLAN, "solo_mode": True}
    )

    command = CursorNativeSession(session)._build_command()

    assert command[-1] == "acp"
    assert "--yolo" not in command


# ── Claude command building ─────────────────────────────────────────────────


def test_claude_command_includes_streaming_flags() -> None:
    sess = _session()
    cmd = ClaudeNativeSession(sess)._build_command()
    assert "--print" in cmd
    assert "--input-format" in cmd
    assert "stream-json" in cmd
    assert "--output-format" in cmd
    assert "--include-partial-messages" in cmd
    assert "--verbose" in cmd


def test_claude_command_solo_mode_adds_dangerously_skip() -> None:
    sess = _session()
    sess.solo_mode = True
    cmd = ClaudeNativeSession(sess)._build_command()
    assert "--dangerously-skip-permissions" in cmd


def test_claude_command_uses_session_id_for_unverified_pinned_id() -> None:
    """A constructive (unverified) agent_session_id must use --session-id,
    which creates the conversation, not --resume (which requires it to exist)."""
    sess = _session()
    sess.agent_session_id = "abc-123"
    cmd = ClaudeNativeSession(sess)._build_command()
    assert "--session-id" in cmd
    assert "abc-123" in cmd
    assert "--resume" not in cmd


def test_claude_command_uses_resume_for_verified_id() -> None:
    """Once the provider has emitted the id (verified), use --resume so a
    missing conversation fails closed rather than silently creating a new one."""
    sess = _session()
    sess.agent_session_id = "abc-123"
    native = ClaudeNativeSession(sess)
    native._conversation_id_verified = True
    cmd = native._build_command()
    assert "--resume" in cmd
    assert "abc-123" in cmd
    assert "--session-id" not in cmd


def test_verified_flag_seeded_from_session_not_inferred_from_uuid() -> None:
    """``_conversation_id_verified`` must come from the persisted
    ``agent_session_id_verified`` flag, never inferred from the mere presence
    of a UUID. A constructive (unverified) id must use ``--session-id`` even
    though it looks like a real conversation id."""
    sess = _session()
    sess.agent_session_id = str(__import__("uuid").uuid4())
    sess.agent_session_id_verified = False
    native = ClaudeNativeSession(sess)
    assert native._conversation_id_verified is False
    cmd = native._build_command()
    assert "--session-id" in cmd
    assert "--resume" not in cmd


def test_verified_flag_true_seeds_conversation_id_verified() -> None:
    """A persisted ``agent_session_id_verified=True`` seeds
    ``_conversation_id_verified=True`` so the first turn after a cold restart
    uses ``--resume`` rather than ``--session-id``."""
    sess = _session()
    sess.agent_session_id = "captured-id"
    sess.agent_session_id_verified = True
    native = ClaudeNativeSession(sess)
    assert native._conversation_id_verified is True
    cmd = native._build_command()
    assert "--resume" in cmd
    assert "captured-id" in cmd
    assert "--session-id" not in cmd


# ── per-tab settings file on Chat one-shot commands ─────────────────────────


def test_claude_command_passes_tab_settings_file_when_present(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """Chat one-shot turns must re-assert the tab env at CLI-settings
    precedence via the same per-tab settings file terminal launches use;
    otherwise user-level ~/.claude/settings.json env overrides the provider
    env that only arrives through the process environment."""
    sess = _session()  # tab_id="tab-1"
    settings_file = tmp_path / "launch_env" / "tab-1.settings.json"
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text(
        '{"env": {"ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic"}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(native_module, "_runtime_home", lambda: tmp_path)

    cmd = ClaudeNativeSession(sess)._build_command()

    assert "--settings" in cmd
    assert cmd[cmd.index("--settings") + 1] == str(settings_file)


def test_claude_command_skips_settings_arg_when_file_missing(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """A session without a persisted per-tab settings file (e.g. a workspace
    session or a tab created before the file-writing path existed) must not
    gain a --settings argument."""
    sess = _session()
    monkeypatch.setattr(native_module, "_runtime_home", lambda: tmp_path)

    cmd = ClaudeNativeSession(sess)._build_command()

    assert "--settings" not in cmd


# ── Interactive question protocol guidance (chat "no timeout") ──────────────


def test_claude_command_includes_question_protocol_guidance() -> None:
    """Claude injects the wait-guidance as a system prompt so the agent treats
    the non-interactive auto-decline of AskUserQuestion as 'still pending in
    the UI' rather than 'the user declined'."""
    sess = _session()
    cmd = ClaudeNativeSession(sess)._build_command()
    assert "--append-system-prompt" in cmd
    idx = cmd.index("--append-system-prompt")
    assert cmd[idx + 1] == QUESTION_PROTOCOL_GUIDANCE


def test_question_protocol_guidance_wrap_and_strip_round_trip() -> None:
    """wrap() prepends a sentinel block; strip() removes it exactly, leaving
    the original user text."""
    clean = "请帮我清理这个目录"
    wrapped = wrap_question_protocol_guidance(clean)
    assert wrapped.startswith("<<<HUB_QUESTION_PROTOCOL_V1>>>")
    assert QUESTION_PROTOCOL_GUIDANCE in wrapped
    assert wrapped.endswith(clean)
    assert strip_question_protocol_guidance(wrapped) == clean


def test_strip_question_protocol_guidance_is_noop_without_block() -> None:
    """Ordinary user messages (no sentinel block) pass through untouched."""
    assert strip_question_protocol_guidance("just a user message") == "just a user message"
    assert strip_question_protocol_guidance("") == ""


def test_strip_question_protocol_guidance_leaves_malformed_block_untouched() -> None:
    """An open sentinel without its close marker is left as-is (fail-safe, so
    a legitimate message containing the marker is never truncated)."""
    malformed = "<<<HUB_QUESTION_PROTOCOL_V1>>> some user text"
    assert strip_question_protocol_guidance(malformed) == malformed


def test_image_attachment_guidance_wrap_and_strip_round_trip(tmp_path: Path) -> None:
    """wrap() prepends a sentinel block listing the image paths; strip()
    removes it exactly, leaving the original user text."""
    img = tmp_path / "a.png"
    img.write_bytes(_VALID_PNG)
    clean = "what color is this?"
    wrapped = wrap_image_attachment_guidance(clean, [img])
    assert wrapped.startswith("<<<HUB_IMAGE_ATTACHMENT_V1>>>")
    assert str(img) in wrapped
    assert wrapped.endswith(clean)
    assert strip_image_attachment_guidance(wrapped) == clean
    # No images → no-op.
    assert wrap_image_attachment_guidance(clean, []) == clean


def test_strip_image_attachment_guidance_is_noop_without_block() -> None:
    """Ordinary user messages (no sentinel block) pass through untouched."""
    assert strip_image_attachment_guidance("just a user message") == "just a user message"
    assert strip_image_attachment_guidance("") == ""


def test_strip_image_attachment_guidance_leaves_malformed_block_untouched() -> None:
    """An open sentinel without its close marker is left as-is (fail-safe)."""
    malformed = "<<<HUB_IMAGE_ATTACHMENT_V1>>> /tmp/a.png"
    assert strip_image_attachment_guidance(malformed) == malformed


def test_image_and_question_guidance_strips_compose(tmp_path: Path) -> None:
    """The two sentinel blocks are independent: applying both strips in either
    order recovers the original text (the transport wraps images outermost)."""
    img = tmp_path / "a.png"
    img.write_bytes(_VALID_PNG)
    clean = "请描述这张图"
    wrapped = wrap_image_attachment_guidance(wrap_question_protocol_guidance(clean), [img])
    assert strip_question_protocol_guidance(strip_image_attachment_guidance(wrapped)) == clean
    assert strip_image_attachment_guidance(strip_question_protocol_guidance(wrapped)) == clean


@pytest.mark.asyncio
async def test_cursor_send_text_sends_clean_prompt_over_acp_without_oneshot_sentinel() -> None:
    """Cursor ACP handles AskQuestion via blocking ``cursor/ask_question`` RPC,
    so ``_send_text`` sends the prompt directly over ``session/prompt`` without
    injecting the one-shot auto-reject sentinel."""
    sess = _session(AgentType.CURSOR)
    native = CursorNativeSession(sess)
    native._started = True
    native._process = MagicMock(returncode=None, wait=AsyncMock(return_value=0))
    native._acp_session_id = "acp-sid-1"
    native._applied_mode = "agent"
    loop = asyncio.get_running_loop()
    mock_write = AsyncMock(return_value=(1, loop.create_future()))
    try:
        with patch.object(native, "_write_request", mock_write):
            await native._send_text("hello")
        mock_write.assert_awaited_once()
        assert mock_write.await_args is not None
        assert mock_write.await_args.args[0] == "session/prompt"
        prompt_items = mock_write.await_args.args[1]["prompt"]
        assert prompt_items == [{"type": "text", "text": "hello"}]
    finally:
        await native.stop()


# ── Hub Chat runtime / self-scheduling guidance (first turn, native only) ────


_RUNTIME_MARKER_PAIRS = (
    ("<claude_hub_instructions>", "</claude_hub_instructions>"),
    ("<<<HUB_RUNTIME_V1>>>", "<<<END_HUB_RUNTIME_V1>>>"),
)


def _wrap_legacy_runtime_guidance(text: str) -> str:
    return f"<<<HUB_RUNTIME_V1>>>\nHistorical runtime advice.\n<<<END_HUB_RUNTIME_V1>>>\n\n{text}"


@pytest.fixture(params=["current", "legacy"])
def runtime_wrap(request: pytest.FixtureRequest) -> Callable[[str], str]:
    return (
        wrap_hub_runtime_guidance if request.param == "current" else _wrap_legacy_runtime_guidance
    )


def test_hub_runtime_guidance_wrap_and_strip_round_trip() -> None:
    """wrap() prepends a sentinel block; strip() removes it exactly, leaving
    the original user text."""
    clean = "帮我每 5 分钟自查一次进度"
    wrapped = wrap_hub_runtime_guidance(clean)
    assert wrapped.startswith("<claude_hub_instructions>")
    assert HUB_RUNTIME_GUIDANCE in wrapped
    assert wrapped.startswith("<claude_hub_instructions>\nYou are running inside Claude Hub.")
    assert "</claude_hub_instructions>\n\n" in wrapped
    assert "<<<HUB_RUNTIME_V1>>>" not in wrapped
    assert "<<<END_HUB_RUNTIME_V1>>>" not in wrapped
    assert wrapped.endswith(clean)
    assert strip_hub_runtime_guidance(wrapped) == clean


def test_strip_hub_runtime_guidance_is_noop_without_block() -> None:
    """Ordinary user messages (no sentinel block) pass through untouched."""
    assert strip_hub_runtime_guidance("just a user message") == "just a user message"
    assert strip_hub_runtime_guidance("") == ""


@pytest.mark.parametrize("opening,closing", _RUNTIME_MARKER_PAIRS)
def test_strip_hub_runtime_guidance_leaves_malformed_block_untouched(opening, closing) -> None:
    """An open marker without its matching close leaves user text intact."""
    malformed = f"{opening} some user text"
    assert strip_hub_runtime_guidance(malformed) == malformed
    assert strip_hub_runtime_guidance(f"text {closing}") == f"text {closing}"


@pytest.mark.parametrize("opening,closing", _RUNTIME_MARKER_PAIRS)
def test_strip_hub_runtime_guidance_preserves_prefix_and_user_whitespace(opening, closing) -> None:
    text = f"prefix\n{opening}\nold or new advice\n{closing}\n\n  user text\n"
    assert strip_hub_runtime_guidance(text) == "prefix\n  user text\n"


@pytest.mark.parametrize("first", [0, 1])
def test_strip_hub_runtime_guidance_removes_earliest_block_only(first) -> None:
    opening, closing = _RUNTIME_MARKER_PAIRS[first]
    other_open, other_close = _RUNTIME_MARKER_PAIRS[1 - first]
    later = f"{other_open}later instructions{other_close}\n\nuser text"
    text = f"before {opening}first instructions{closing}\n\n{later}"
    assert strip_hub_runtime_guidance(text) == "before " + later


@pytest.mark.parametrize("first", [0, 1])
def test_strip_hub_runtime_guidance_never_pairs_different_formats(first) -> None:
    opening, _ = _RUNTIME_MARKER_PAIRS[first]
    other_open, other_close = _RUNTIME_MARKER_PAIRS[1 - first]
    mismatch = f"{opening}advice{other_close}\nuser text"
    assert strip_hub_runtime_guidance(mismatch) == mismatch
    later_complete = f"{opening}unclosed\n{other_open}complete{other_close}\nuser text"
    assert strip_hub_runtime_guidance(later_complete) == later_complete


def test_hub_runtime_guidance_content_uses_literal_env_and_tab_inbox() -> None:
    """The model must expand the tab id from its own env (no backend
    substitution) and use the durable ordinary Chat inbox."""
    assert "$CLAUDE_HUB_TAB_ID" in HUB_RUNTIME_GUIDANCE
    assert 'tab message "$CLAUDE_HUB_TAB_ID"' in HUB_RUNTIME_GUIDANCE
    assert "--call-id" in HUB_RUNTIME_GUIDANCE
    assert "--interval <seconds>" not in HUB_RUNTIME_GUIDANCE
    assert "tab_message" in HUB_RUNTIME_GUIDANCE
    # The literal marker is the only tab reference; no concrete id is baked in.
    assert "tab-1" not in HUB_RUNTIME_GUIDANCE


@pytest.mark.asyncio
async def test_first_turn_hub_guidance_helper_injects_once() -> None:
    """The per-session helper wraps the first turn only."""
    native = ClaudeNativeSession(_session(AgentType.CLAUDE))
    first, first_seed = await native._with_first_turn_prefixes("first")
    second, second_seed = await native._with_first_turn_prefixes("second")
    assert first.startswith("<claude_hub_instructions>")
    assert first.endswith("first")
    assert second == "second"
    assert "<claude_hub_instructions>" not in second
    assert "<<<HUB_RUNTIME_V1>>>" not in second
    assert first_seed is False and second_seed is False


@pytest.mark.asyncio
async def test_claude_send_message_injects_hub_guidance_once() -> None:
    """Claude Chat: the first turn's stdin envelope carries the guidance; the
    second turn's envelope is the bare user text."""
    native = ClaudeNativeSession(_session(AgentType.CLAUDE))
    mock_spawn = AsyncMock()
    with patch.object(native, "_spawn_oneshot", mock_spawn):
        await native.send_message("first", [])
        native.acknowledge_turn_complete()
        await native.send_message("second", [])

    def envelope_text(stdin_json: str):
        content = json.loads(stdin_json)["message"]["content"]
        return next(b["text"] for b in content if b.get("type") == "text")

    first = envelope_text(mock_spawn.await_args_list[0].args[1])
    second = envelope_text(mock_spawn.await_args_list[1].args[1])
    assert first.startswith("<claude_hub_instructions>")
    assert HUB_RUNTIME_GUIDANCE in first
    assert first.endswith("first")
    assert second == "second"
    assert "<claude_hub_instructions>" not in second
    assert "<<<HUB_RUNTIME_V1>>>" not in second


@pytest.mark.asyncio
async def test_cursor_send_message_injects_hub_guidance_once() -> None:
    """Cursor ACP Chat: only the first ``session/prompt`` turn carries the Hub
    runtime block; subsequent turns on the persistent session are bare."""
    native = CursorNativeSession(_session(AgentType.CURSOR))
    native._started = True
    native._process = MagicMock(returncode=None, wait=AsyncMock(return_value=0))
    native._acp_session_id = "acp-sid-1"
    native._applied_mode = "agent"
    native._launch_fingerprint = native._configuration_fingerprint()
    loop = asyncio.get_running_loop()
    mock_write = AsyncMock(side_effect=lambda *_a, **_k: (1, loop.create_future()))
    try:
        with patch.object(native, "_write_request", mock_write):
            await native.send_message("first", [])
            native.acknowledge_turn_complete()
            await native.send_message("second", [])

        first = mock_write.await_args_list[0].args[1]["prompt"][0]["text"]
        second = mock_write.await_args_list[1].args[1]["prompt"][0]["text"]
        assert "<claude_hub_instructions>" in first
        assert first.endswith("first")
        assert second == "second"
        assert "<claude_hub_instructions>" not in second
    finally:
        await native.stop()


@pytest.mark.asyncio
async def test_codex_send_message_injects_hub_guidance_once() -> None:
    """Codex Chat: only the first turn/start input carries the guidance."""
    native = CodexNativeSession(_session(AgentType.CODEX))
    # Skip the persistent app-server handshake; drives turn/start directly.
    native._started = True
    native._process = MagicMock()
    mock_request = AsyncMock(return_value={})
    with patch.object(native, "_send_request", mock_request):
        await native.send_message("first", [])
        native.acknowledge_turn_complete()
        await native.send_message("second", [])

    first = mock_request.await_args_list[0].args[1]["input"][0]["text"]
    second = mock_request.await_args_list[1].args[1]["input"][0]["text"]
    assert first.startswith("<claude_hub_instructions>")
    assert HUB_RUNTIME_GUIDANCE in first
    assert first.endswith("first")
    assert second == "second"
    assert "<claude_hub_instructions>" not in second
    assert "<<<HUB_RUNTIME_V1>>>" not in second


@pytest.mark.asyncio
async def test_codex_capability_metadata_retries_after_empty_model_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv(
        "CLAUDE_HUB_CODEX_FALLBACK_MODELS",
        "gpt-example-model-c886ad270fea,gpt-example-model-d050a243e4ed",
    )
    native = CodexNativeSession(_session(AgentType.CODEX))
    native._mode_discovery_attempted = True
    responses = iter(
        [
            {"data": []},
            {
                "data": [
                    {
                        "model": "recovered-model",
                        "displayName": "Recovered Model",
                        "description": "Recovered metadata",
                    }
                ]
            },
        ]
    )
    native.start = AsyncMock()  # type: ignore[method-assign]
    native._send_request = AsyncMock(side_effect=lambda *_args: next(responses))  # type: ignore[method-assign]

    await native.prepare_capabilities()
    first = native.capabilities()
    assert native._model_discovery_attempted is False
    await native.prepare_capabilities()
    recovered = native.capabilities()

    assert first.metadata_cacheable is False
    assert first.available_models
    assert native._model_discovery_attempted is True
    assert recovered.metadata_cacheable is False
    assert recovered.available_models[0].id == "recovered-model"
    assert {"gpt-example-model-c886ad270fea", "gpt-example-model-d050a243e4ed"} <= {
        item.id for item in recovered.available_models
    }
    assert native._send_request.await_count == 2


def test_terminal_session_never_gets_native_guidance_injection() -> None:
    """Terminal (non-Chat) sessions never construct a ProviderSession, so the
    first-turn wrap that lives on its send path cannot run for them."""
    with pytest.raises(ValueError):
        create_native_session(_session(AgentType.TERMINAL))
    # The strip path is inert for ordinary terminal text regardless.
    assert strip_hub_runtime_guidance("ls -la") == "ls -la"


# ── Provider subprocess env: CLAUDE_HUB_TAB_ID for every native Chat ─────────

_NATIVE_SESSION_CASES = [
    (ClaudeNativeSession, AgentType.CLAUDE),
    (CursorNativeSession, AgentType.CURSOR),
    (CodexNativeSession, AgentType.CODEX),
    (TraexNativeSession, AgentType.TRAEX),
]


@pytest.mark.parametrize("session_cls,agent_type", _NATIVE_SESSION_CASES)
def test_build_env_injects_tab_id_for_native_chat_provider(
    monkeypatch: MonkeyPatch, session_cls: Any, agent_type: AgentType
) -> None:
    """Every native Chat provider subprocess must carry CLAUDE_HUB_TAB_ID so
    the first-turn guidance's ``$CLAUDE_HUB_TAB_ID`` reference actually
    resolves. Without the ``_build_env`` overlay only Claude (via its
    --settings file) had it; Cursor/Codex/TraeX started without it and a
    self-scheduled command expanded --tab-id to empty."""
    monkeypatch.delenv("CLAUDE_HUB_TAB_ID", raising=False)
    native = session_cls(_session(agent_type))  # tab_id == "tab-1"
    assert native._build_env()["CLAUDE_HUB_TAB_ID"] == "tab-1"


@pytest.mark.parametrize("session_cls,agent_type", _NATIVE_SESSION_CASES)
def test_build_env_does_not_override_explicit_tab_id(
    monkeypatch: MonkeyPatch, session_cls: Any, agent_type: AgentType
) -> None:
    """setdefault keeps an explicit tab id (from session.env or the parent
    process env) authoritative; the overlay never clobbers it."""
    # Explicit session.env value wins over the session's own tab_id.
    monkeypatch.delenv("CLAUDE_HUB_TAB_ID", raising=False)
    sess = _session(agent_type)
    sess.env = {"CLAUDE_HUB_TAB_ID": "explicit-tab"}
    assert session_cls(sess)._build_env()["CLAUDE_HUB_TAB_ID"] == "explicit-tab"

    # An inherited parent-process value is likewise preserved (not replaced).
    monkeypatch.setenv("CLAUDE_HUB_TAB_ID", "parent-tab")
    sess2 = _session(agent_type)
    sess2.env = {}
    assert session_cls(sess2)._build_env()["CLAUDE_HUB_TAB_ID"] == "parent-tab"


def test_build_env_without_tab_id_omits_overlay(monkeypatch: MonkeyPatch) -> None:
    """A native session with no tab id must not inject an empty/placeholder
    CLAUDE_HUB_TAB_ID."""
    monkeypatch.delenv("CLAUDE_HUB_TAB_ID", raising=False)
    sess = _session(AgentType.CODEX)
    sess.tab_id = ""
    assert "CLAUDE_HUB_TAB_ID" not in CodexNativeSession(sess)._build_env()


@pytest.mark.asyncio
async def test_native_provider_env_selection_uses_final_session_environment(
    monkeypatch: MonkeyPatch,
) -> None:
    session = _session(AgentType.CURSOR)
    session.env = {
        "CURSOR_API_ENDPOINT": "https://cursor.example",
        "HTTPS_PROXY": "http://proxy.example:7890",
    }
    native = CursorNativeSession(session)
    captured: dict[str, Any] = {}

    async def fake_select(provider: str, env: Dict[str, str]) -> Dict[str, str]:
        captured["provider"] = provider
        captured["env"] = dict(env)
        selected = dict(env)
        selected.pop("HTTPS_PROXY", None)
        return selected

    monkeypatch.setattr(native_module, "select_provider_subprocess_env", fake_select)
    selected = await native._build_provider_env()

    assert captured["provider"] == "cursor"
    assert captured["env"]["CURSOR_API_ENDPOINT"] == "https://cursor.example"
    assert captured["env"]["HTTPS_PROXY"] == "http://proxy.example:7890"
    assert "HTTPS_PROXY" not in selected


@pytest.mark.asyncio
async def test_native_provider_network_failure_is_exposed_as_last_error(
    monkeypatch: MonkeyPatch,
) -> None:
    native = CursorNativeSession(_session(AgentType.CURSOR))

    async def fail_select(provider: str, env: Dict[str, str]) -> Dict[str, str]:
        raise native_module.ProviderNetworkError("direct tcp failure; proxy timeout failure")

    monkeypatch.setattr(native_module, "select_provider_subprocess_env", fail_select)
    with pytest.raises(native_module.ProviderNetworkError, match="direct tcp failure"):
        await native._build_provider_env()
    assert native.last_error == "direct tcp failure; proxy timeout failure"


@pytest.mark.asyncio
async def test_claude_selection_reads_and_overrides_high_precedence_settings(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    launch_dir = tmp_path / "launch_env"
    launch_dir.mkdir()
    base_settings = launch_dir / "tab-1.settings.json"
    base_settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": "https://relay.example/v1",
                    "HTTPS_PROXY": "http://proxy-user:proxy-sensitive@proxy.example:7890",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(native_module, "_runtime_home", lambda: tmp_path)
    session = _session(AgentType.CLAUDE)
    session.env = {"CLAUDE_HUB_PROVIDER_NETWORK_MODE": "auto"}
    native = ClaudeNativeSession(session)
    captured: dict[str, str] = {}

    async def fake_select(provider: str, env: Dict[str, str]) -> Dict[str, str]:
        assert provider == "claude"
        captured.update(env)
        return {
            key: value
            for key, value in env.items()
            if key.lower() not in {"http_proxy", "https_proxy", "all_proxy"}
        }

    monkeypatch.setattr(native_module, "select_provider_subprocess_env", fake_select)
    selected = await native._build_provider_env()
    selected_settings = native._write_selected_settings(selected)

    assert captured["ANTHROPIC_BASE_URL"] == "https://relay.example/v1"
    assert captured["HTTPS_PROXY"].endswith("@proxy.example:7890")
    assert selected_settings is not None
    payload = json.loads(selected_settings.read_text(encoding="utf-8"))
    assert payload["env"]["ANTHROPIC_BASE_URL"] == "https://relay.example/v1"
    assert payload["env"]["HTTPS_PROXY"] == ""
    assert payload["env"]["https_proxy"] == ""
    assert selected_settings.stat().st_mode & 0o777 == 0o600
    selected_settings.unlink()


@pytest.mark.asyncio
async def test_claude_auto_probe_timeouts_launch_one_turn_with_existing_proxy(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    for key in (
        "http_proxy",
        "HTTP_PROXY",
        "https_proxy",
        "HTTPS_PROXY",
        "all_proxy",
        "ALL_PROXY",
        "no_proxy",
        "NO_PROXY",
    ):
        monkeypatch.delenv(key, raising=False)
    launch_dir = tmp_path / "launch_env"
    launch_dir.mkdir()
    env = {
        "ANTHROPIC_BASE_URL": "https://provider.example",
        "ANTHROPIC_MODEL": "configured-model",
        "ANTHROPIC_API_KEY": "test-credential",
        "HTTPS_PROXY": "http://proxy.example:7890",
        "CLAUDE_HUB_PROVIDER_NETWORK_MODE": "auto",
    }
    settings = launch_dir / "tab-1.settings.json"
    settings.write_text(json.dumps({"env": env}), encoding="utf-8")
    monkeypatch.setattr(native_module, "_runtime_home", lambda: tmp_path)
    probes: list[Optional[str]] = []

    async def timeout_probe(endpoint: str, proxy: Optional[str]) -> ProbeResult:
        probes.append(proxy)
        return ProbeResult(False, "timeout")

    selector = ProviderNetworkSelector(probe=timeout_probe)
    monkeypatch.setattr(native_module, "select_provider_subprocess_env", selector.select)
    session = _session(AgentType.CLAUDE)
    session.env = dict(env)
    native = ClaudeNativeSession(session)
    launches: list[tuple[list[str], str]] = []

    async def capture_spawn(cmd: list[str], stdin: str) -> None:
        launches.append((cmd, stdin))
        prepared = native._prepared_provider_env
        assert prepared is not None
        assert prepared["HTTPS_PROXY"] == env["HTTPS_PROXY"]
        selected_settings = Path(cmd[cmd.index("--settings") + 1])
        selected_env = json.loads(selected_settings.read_text())["env"]
        for key, value in env.items():
            assert selected_env[key] == value

    monkeypatch.setattr(native, "_spawn_oneshot", capture_spawn)
    try:
        await native.send_message("test turn", [])
        assert len(launches) == 1
        envelope = json.loads(launches[0][1])
        assert "test turn" in envelope["message"]["content"][-1]["text"]
        assert probes == [None, env["HTTPS_PROXY"]]
        assert native.last_error is None
        assert json.loads(settings.read_text())["env"] == env
    finally:
        for path in launch_dir.glob("*.network-*.settings.json"):
            path.unlink()
        await native.stop()


@pytest.mark.asyncio
async def test_claude_timeout_fallback_keeps_explicitly_disabled_proxies_disabled(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    launch_dir = tmp_path / "launch_env"
    launch_dir.mkdir()
    env = {
        "ANTHROPIC_BASE_URL": "https://provider.example",
        "CLAUDE_HUB_PROVIDER_NETWORK_MODE": "auto",
        "http_proxy": "",
        "HTTP_PROXY": "http://disabled.example:7890",
        "https_proxy": "",
        "HTTPS_PROXY": "http://disabled.example:7890",
        "all_proxy": "",
        "ALL_PROXY": "http://disabled.example:7890",
    }
    (launch_dir / "tab-1.settings.json").write_text(json.dumps({"env": env}))
    monkeypatch.setattr(native_module, "_runtime_home", lambda: tmp_path)

    async def timeout_probe(endpoint: str, proxy: Optional[str]) -> ProbeResult:
        assert proxy is None
        return ProbeResult(False, "timeout")

    selector = ProviderNetworkSelector(probe=timeout_probe)
    monkeypatch.setattr(native_module, "select_provider_subprocess_env", selector.select)
    session = _session(AgentType.CLAUDE)
    session.env = dict(env)
    native = ClaudeNativeSession(session)

    selected = await native._build_provider_env()
    assert all(selected[key] == value for key, value in env.items())
    selected_settings = native._write_selected_settings(selected)
    assert selected_settings is not None
    try:
        settings_env = json.loads(selected_settings.read_text())["env"]
        for key in (
            "http_proxy",
            "HTTP_PROXY",
            "https_proxy",
            "HTTPS_PROXY",
            "all_proxy",
            "ALL_PROXY",
        ):
            assert settings_env[key] == ""
    finally:
        selected_settings.unlink()


@pytest.mark.asyncio
async def test_claude_uses_same_settings_snapshot_when_file_changes_after_probe(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    launch_dir = tmp_path / "launch_env"
    launch_dir.mkdir()
    base_settings = launch_dir / "tab-1.settings.json"
    base_settings.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://old.example/v1"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(native_module, "_runtime_home", lambda: tmp_path)
    session = _session(AgentType.CLAUDE)
    session.env = {"CLAUDE_HUB_PROVIDER_NETWORK_MODE": "direct"}
    native = ClaudeNativeSession(session)

    async def change_after_snapshot(provider: str, env: Dict[str, str]) -> Dict[str, str]:
        assert env["ANTHROPIC_BASE_URL"] == "https://old.example/v1"
        base_settings.write_text(
            json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://new.example/v1"}}),
            encoding="utf-8",
        )
        return dict(env)

    monkeypatch.setattr(native_module, "select_provider_subprocess_env", change_after_snapshot)
    selected = await native._build_provider_env()
    selected_settings = native._write_selected_settings(selected)

    assert selected_settings is not None
    payload = json.loads(selected_settings.read_text(encoding="utf-8"))
    assert payload["env"]["ANTHROPIC_BASE_URL"] == "https://old.example/v1"
    selected_settings.unlink()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "settings_content",
    ["{not-json", "[]", '{"env": ["not", "an", "object"]}', '{"env": {"KEY": 1}}'],
)
async def test_claude_malformed_existing_settings_fail_before_selection(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
    settings_content: str,
) -> None:
    launch_dir = tmp_path / "launch_env"
    launch_dir.mkdir()
    (launch_dir / "tab-1.settings.json").write_text(settings_content, encoding="utf-8")
    monkeypatch.setattr(native_module, "_runtime_home", lambda: tmp_path)
    select = AsyncMock(return_value={})
    spawn = AsyncMock()
    monkeypatch.setattr(native_module, "select_provider_subprocess_env", select)
    native = ClaudeNativeSession(_session(AgentType.CLAUDE))
    monkeypatch.setattr(native, "_spawn_oneshot", spawn)

    with pytest.raises(native_module.ProviderNetworkError, match="Claude tab settings"):
        await native.send_message("must not launch", [])

    select.assert_not_awaited()
    spawn.assert_not_awaited()
    assert not native.turn_in_flight
    assert list(launch_dir.glob("*.network-*.settings.json")) == []


@pytest.mark.asyncio
async def test_claude_unreadable_existing_settings_fail_before_selection(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    launch_dir = tmp_path / "launch_env"
    launch_dir.mkdir()
    (launch_dir / "tab-1.settings.json").mkdir()
    monkeypatch.setattr(native_module, "_runtime_home", lambda: tmp_path)
    select = AsyncMock(return_value={})
    spawn = AsyncMock()
    monkeypatch.setattr(native_module, "select_provider_subprocess_env", select)
    native = ClaudeNativeSession(_session(AgentType.CLAUDE))
    monkeypatch.setattr(native, "_spawn_oneshot", spawn)

    with pytest.raises(native_module.ProviderNetworkError, match="unreadable or malformed"):
        await native.send_message("must not launch", [])

    select.assert_not_awaited()
    spawn.assert_not_awaited()
    assert not native.turn_in_flight
    assert list(launch_dir.glob("*.network-*.settings.json")) == []


@pytest.mark.asyncio
async def test_claude_missing_settings_preserves_inherited_endpoint_without_promotion(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(native_module, "_runtime_home", lambda: tmp_path)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://parent.example")
    session = _session(AgentType.CLAUDE)
    session.env = {"CLAUDE_HUB_PROVIDER_NETWORK_MODE": "auto"}
    native = ClaudeNativeSession(session)
    captured: Dict[str, str] = {}

    async def fake_select(provider: str, env: Dict[str, str]) -> Dict[str, str]:
        captured.update(env)
        return dict(env)

    monkeypatch.setattr(native_module, "select_provider_subprocess_env", fake_select)
    selected = await native._build_provider_env()
    selected_settings = native._write_selected_settings(selected)

    assert "ANTHROPIC_BASE_URL" not in captured
    assert selected["ANTHROPIC_BASE_URL"] == "https://parent.example"
    assert selected_settings is None


@pytest.mark.asyncio
async def test_claude_tab_without_endpoint_does_not_promote_parent_endpoint(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    launch_dir = tmp_path / "launch_env"
    launch_dir.mkdir()
    base_settings = launch_dir / "tab-1.settings.json"
    base_settings.write_text(
        json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "test-credential"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(native_module, "_runtime_home", lambda: tmp_path)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://parent.example")
    session = _session(AgentType.CLAUDE)
    session.env = {"CLAUDE_HUB_PROVIDER_NETWORK_MODE": "auto"}
    native = ClaudeNativeSession(session)
    captured: Dict[str, str] = {}

    async def fake_select(provider: str, env: Dict[str, str]) -> Dict[str, str]:
        captured.update(env)
        return dict(env)

    monkeypatch.setattr(native_module, "select_provider_subprocess_env", fake_select)
    selected = await native._build_provider_env()

    assert "ANTHROPIC_BASE_URL" not in captured
    assert selected["ANTHROPIC_BASE_URL"] == "https://parent.example"
    assert native._write_selected_settings(selected) is None
    assert native._build_command()[-1] == str(base_settings)
    assert list(launch_dir.glob("*.network-*.settings.json")) == []


def test_claude_transcript_strips_hub_runtime_guidance_string_content(
    runtime_wrap: Callable[[str], str],
) -> None:
    """A string-content Claude user message carrying the first-turn block
    normalizes back to the clean text (never reaches the timeline/UI)."""
    adapter = ClaudeJsonlAdapter()
    clean = "请帮我清理这个目录"
    raw = {
        "type": "user",
        "message": {"role": "user", "content": runtime_wrap(clean)},
    }
    events = adapter.normalize_line(raw, _ctx())
    assert len(events) == 1
    assert events[0].type == AgentStreamEventType.TURN_STARTED
    assert events[0].payload["summary"] == clean
    assert HUB_RUNTIME_GUIDANCE not in events[0].payload["summary"]
    assert "HUB_RUNTIME" not in events[0].payload["summary"]


def test_claude_transcript_list_text_block_never_surfaces_hub_guidance(
    runtime_wrap: Callable[[str], str],
) -> None:
    """The SDK envelope (list content) the first turn actually uses emits no
    user-text turn_started, so the block cannot surface in the UI."""
    adapter = ClaudeJsonlAdapter()
    raw = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": runtime_wrap("hi")}],
        },
    }
    events = adapter.normalize_line(raw, _ctx())
    for event in events:
        for opening, closing in _RUNTIME_MARKER_PAIRS:
            assert opening not in str(event.payload)
            assert closing not in str(event.payload)
        assert HUB_RUNTIME_GUIDANCE not in str(event.payload)
        assert "Historical runtime advice." not in str(event.payload)


def test_codex_transcript_strips_hub_runtime_guidance(runtime_wrap: Callable[[str], str]) -> None:
    """A Codex ``user_message`` carrying the first-turn block normalizes to the
    clean text (never reaches the timeline/UI)."""
    adapter = CodexJsonlAdapter()
    ctx = NormalizeContext(
        session_id="sess-1",
        tab_id="tab-1",
        agent_type=AgentType.CODEX,
        run_epoch=1,
    )
    clean = "check back in a few minutes"
    raw = {
        "type": "event_msg",
        "payload": {"type": "user_message", "message": runtime_wrap(clean)},
    }
    events = adapter.normalize_line(raw, ctx)
    assert len(events) == 1
    assert events[0].type == AgentStreamEventType.TURN_STARTED
    assert events[0].payload["summary"] == clean
    assert "HUB_RUNTIME" not in events[0].payload["summary"]


def test_cursor_transcript_strips_hub_runtime_guidance(runtime_wrap: Callable[[str], str]) -> None:
    """A Cursor user row carrying the first-turn block normalizes to the clean
    text (never reaches the timeline/UI)."""
    adapter = CursorCliTranscriptAdapter()
    ctx = NormalizeContext(
        session_id="sess-1",
        tab_id="tab-1",
        agent_type=AgentType.CURSOR,
        run_epoch=1,
    )
    clean = "列一下文件"
    raw = {
        "role": "user",
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": runtime_wrap(clean)}],
        },
    }
    events = adapter.normalize_line(raw, ctx)
    assert len(events) == 1
    assert events[0].type == AgentStreamEventType.TURN_STARTED
    assert events[0].payload["summary"] == clean
    assert "HUB_RUNTIME" not in events[0].payload["summary"]


def test_first_turn_blocks_strip_in_normalizer_order(
    tmp_path: Path, runtime_wrap: Callable[[str], str]
) -> None:
    """A Cursor first turn can carry image + question + Hub runtime blocks
    together; stripping in the normalizer's order (question, image, hub)
    recovers exactly the original text."""
    img = tmp_path / "a.png"
    img.write_bytes(_VALID_PNG)
    clean = "请描述这张图并稍后自查"
    wrapped = wrap_image_attachment_guidance(
        wrap_question_protocol_guidance(runtime_wrap(clean)), [img]
    )
    recovered = strip_hub_runtime_guidance(
        strip_image_attachment_guidance(strip_question_protocol_guidance(wrapped))
    )
    assert recovered == clean


@pytest.mark.parametrize("agent_type", [AgentType.CLAUDE, AgentType.CODEX])
def test_fork_extract_user_text_strips_hub_runtime_guidance(
    runtime_wrap: Callable[[str], str], agent_type: AgentType
) -> None:
    """edit-resend matches an edited turn to a provider user message by exact
    clean text; the first-turn wrapped block must be stripped or the first
    turn would be unmappable."""
    from claude_hub.services.agent_stream.transcript_fork import _extract_user_text

    clean = "edit this first turn"
    if agent_type == AgentType.CODEX:
        obj = {
            "type": "event_msg",
            "payload": {"type": "user_message", "message": runtime_wrap(clean)},
        }
    else:
        obj = {"type": "user", "message": {"role": "user", "content": runtime_wrap(clean)}}
    assert _extract_user_text(obj, agent_type) == clean


# ── Claude stream_event normalization ───────────────────────────────────────


def test_claude_message_start_maps_to_turn_started() -> None:
    adapter = ClaudeJsonlAdapter()
    raw = {
        "type": "stream_event",
        "event": {"type": "message_start", "message": {"id": "msg-1", "role": "assistant"}},
    }
    events = adapter.normalize_line(raw, _ctx())
    assert len(events) == 1
    assert events[0].type == AgentStreamEventType.TURN_STARTED


def test_claude_text_delta_maps_to_text_delta() -> None:
    adapter = ClaudeJsonlAdapter()
    raw = {
        "type": "stream_event",
        "event": {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "text_delta", "text": "Hello"},
        },
    }
    events = adapter.normalize_line(raw, _ctx())
    assert len(events) == 1
    assert events[0].type == AgentStreamEventType.TEXT_DELTA
    assert events[0].payload["text"] == "Hello"


def test_claude_thinking_delta_maps_to_thinking_delta() -> None:
    adapter = ClaudeJsonlAdapter()
    raw = {
        "type": "stream_event",
        "event": {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "The user wants"},
        },
    }
    events = adapter.normalize_line(raw, _ctx())
    assert len(events) == 1
    assert events[0].type == AgentStreamEventType.THINKING_DELTA
    assert events[0].payload["text"] == "The user wants"


def test_claude_message_stop_does_not_emit_turn_completed() -> None:
    """``message_stop`` must NOT emit TURN_COMPLETED.

    The provider may still emit a final top-level ``assistant`` snapshot and a
    ``result`` record after ``message_stop``. TURN_COMPLETED is emitted on the
    top-level ``result`` record instead, so the final assistant/tool records
    always precede the turn-completion event.
    """
    adapter = ClaudeJsonlAdapter()
    raw = {"type": "stream_event", "event": {"type": "message_stop"}}
    events = adapter.normalize_line(raw, _ctx())
    assert events == []


def test_claude_result_emits_turn_completed() -> None:
    """The top-level ``result`` record emits TURN_COMPLETED."""
    adapter = ClaudeJsonlAdapter()
    raw = {"type": "result"}
    events = adapter.normalize_line(raw, _ctx())
    assert len(events) == 1
    assert events[0].type == AgentStreamEventType.TURN_COMPLETED


def test_claude_interleaved_subagent_does_not_duplicate_main_text_or_thinking() -> None:
    """Interleaved ``parent_tool_use_id`` sub-agent records must not clobber the
    main thread's ``_TurnAccumulator`` or cause final ``assistant`` snapshots to
    re-emit already-streamed main text/thinking (or fail reconciliation).
    """
    adapter = ClaudeJsonlAdapter()
    ctx = _ctx()
    emitted: List[AgentStreamEvent] = []

    records: List[Dict[str, Any]] = [
        {
            "type": "stream_event",
            "event": {"type": "message_start", "message": {"id": "m-main", "role": "assistant"}},
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "先给用户一个简短告知"},
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 1,
                "delta": {
                    "type": "text_delta",
                    "text": "实现和针对性验证已完成，正在等待最后的完整后端回归与独立审查结果；随后会给出分支/S",
                },
            },
        },
        # Background sub-agent starts and emits its first block with its own message.id
        {
            "type": "stream_event",
            "parent_tool_use_id": "call_sub_1",
            "event": {"type": "message_start", "message": {"id": "m-sub", "role": "assistant"}},
        },
        {
            "type": "assistant",
            "parent_tool_use_id": "call_sub_1",
            "message": {
                "id": "m-sub",
                "content": [{"type": "thinking", "thinking": "Subagent checking files."}],
            },
        },
        # Main agent streams remaining deltas before its final snapshot arrives
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "进展。"},
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "HA 与验证汇总。"},
            },
        },
        # Sub-agent emits its second block sharing m-sub; must not collide with main text
        {
            "type": "assistant",
            "parent_tool_use_id": "call_sub_1",
            "message": {
                "id": "m-sub",
                "content": [{"type": "text", "text": "Subagent finished check."}],
            },
        },
        # Main agent emits authoritative snapshots for m-main
        {
            "type": "assistant",
            "message": {
                "id": "m-main",
                "content": [{"type": "thinking", "thinking": "先给用户一个简短告知进展。"}],
            },
        },
        {
            "type": "assistant",
            "message": {
                "id": "m-main",
                "content": [
                    {
                        "type": "text",
                        "text": "实现和针对性验证已完成，正在等待最后的完整后端回归与独立审查结果；随后会给出分支/SHA 与验证汇总。",
                    }
                ],
            },
        },
        {"type": "result", "subtype": "success"},
    ]

    for record in records:
        emitted.extend(adapter.normalize_line(record, ctx))

    main_text = "".join(
        e.payload["text"]
        for e in emitted
        if e.type == AgentStreamEventType.TEXT_DELTA and not e.payload.get("subagent_thread")
    )
    main_thinking = "".join(
        e.payload["text"]
        for e in emitted
        if e.type == AgentStreamEventType.THINKING_DELTA and not e.payload.get("subagent_thread")
    )
    sub_text = "".join(
        e.payload["text"]
        for e in emitted
        if e.type == AgentStreamEventType.TEXT_DELTA
        and e.payload.get("subagent_thread") == "call_sub_1"
    )
    errors = [e for e in emitted if e.type == AgentStreamEventType.ERROR]
    turn_starts = [e for e in emitted if e.type == AgentStreamEventType.TURN_STARTED]

    assert (
        main_text
        == "实现和针对性验证已完成，正在等待最后的完整后端回归与独立审查结果；随后会给出分支/SHA 与验证汇总。"
    )
    assert main_thinking == "先给用户一个简短告知进展。"
    assert sub_text == "Subagent finished check."
    assert errors == []
    assert len(turn_starts) == 1
    assert adapter._turn_state == {}


def test_claude_subagent_reconcile_mismatch_and_lifecycle_stay_subthread_scoped() -> None:
    """Sub-agent reconciliation errors and user/result records must stay inside
    ``subagent_thread`` as STATUS (``provider_status="error"``) and never emit
    parent-level ``TURN_STARTED``, ``TURN_COMPLETED``, or ``ERROR``.
    """
    adapter = ClaudeJsonlAdapter()
    ctx = _ctx()
    emitted: List[AgentStreamEvent] = []

    records: List[Dict[str, Any]] = [
        {
            "type": "user",
            "parent_tool_use_id": "call_sub_2",
            "message": {"content": "Subagent prompt text"},
        },
        {
            "type": "stream_event",
            "parent_tool_use_id": "call_sub_2",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "streamed prefix"},
            },
        },
        {
            "type": "assistant",
            "parent_tool_use_id": "call_sub_2",
            "message": {
                "id": "m-sub-mismatch",
                "content": [{"type": "text", "text": "streamed prefix"}],
            },
        },
        {
            "type": "assistant",
            "parent_tool_use_id": "call_sub_2",
            "message": {
                "id": "m-sub-mismatch",
                "content": [{"type": "text", "text": "divergent snapshot"}],
            },
        },
        {
            "type": "result",
            "parent_tool_use_id": "call_sub_2",
            "is_error": True,
            "result": "subagent failed",
        },
    ]

    for record in records:
        emitted.extend(adapter.normalize_line(record, ctx))

    assert not any(
        e.type
        in {
            AgentStreamEventType.TURN_STARTED,
            AgentStreamEventType.TURN_COMPLETED,
            AgentStreamEventType.ERROR,
        }
        for e in emitted
    )
    status_events = [e for e in emitted if e.type == AgentStreamEventType.STATUS]
    assert len(status_events) == 2
    assert all(e.payload.get("subagent_thread") == "call_sub_2" for e in status_events)
    assert all(e.payload.get("provider_status") == "error" for e in status_events)


@pytest.mark.parametrize(
    ("fields", "accepted"),
    [
        ({"origin": {"kind": "task-notification"}, "num_turns": 0, "result": ""}, False),
        ({"origin": {"kind": "task-notification"}, "is_error": True}, False),
        ({"origin": {"kind": "peer"}}, False),
        ({"user_message_uuid": "previous-input"}, False),
        ({"user_message_uuids": ["previous-input"]}, False),
        ({"user_message_uuid": "CURRENT"}, True),
        ({"user_message_uuid": "previous-input", "user_message_uuids": ["CURRENT"]}, True),
        ({"user_message_uuid": "CURRENT", "origin": {"kind": "task-notification"}}, True),
        ({"user_message_uuid": "CURRENT", "is_error": True}, True),
        ({"origin": {"kind": "human"}, "num_turns": 0, "result": ""}, True),
        ({"local_command": "clear", "num_turns": 0, "result": ""}, True),
        ({"origin": {"kind": "unclassified"}}, True),
        ({"origin": {"kind": "future-kind"}}, True),
        ({}, True),
    ],
)
def test_claude_result_belongs_to_input(fields, accepted) -> None:
    native = ClaudeNativeSession(_session())
    envelope = json.loads(native._build_stdin("hello"))
    current = envelope["uuid"]
    assert isinstance(current, str) and current
    record = json.loads(
        json.dumps({"type": "result", "subtype": "success", **fields}).replace(
            '"CURRENT"', json.dumps(current)
        )
    )
    assert native.accepts_notification(record) is accepted
    # Provenance must not hide real assistant/tool progress.
    assert native.accepts_notification({**record, "type": "assistant"}) is True
    assert json.loads(native._build_stdin("next"))["uuid"] != current


@pytest.mark.asyncio
@pytest.mark.parametrize("background_error", [False, True])
async def test_claude_background_result_does_not_retire_user_stream(
    tmp_path: Path, monkeypatch: MonkeyPatch, background_error: bool
) -> None:
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    native = ClaudeNativeSession(_session())
    proc = _FakeProcess(stdout_lines=[])
    monkeypatch.setattr(native, "_build_provider_env", AsyncMock(return_value={"PATH": "/bin"}))
    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )
    store = AgentStreamStore("ws-1", "sess-1")
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id="sess-1",
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: native.session,
        store=store,
        native_transport=native,
    )
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        queue = await tailer.subscribe()
        try:
            await tailer.send_message("hello", [], client_turn_id="user-turn")
            assert (
                await asyncio.wait_for(queue.get(), 1)
            ).type == AgentStreamEventType.TURN_STARTED
            generation = native._stdout_generation
            proc.stdout.push(
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": background_error,
                        "origin": {"kind": "task-notification"},
                        "num_turns": 0,
                        "result": "",
                    }
                ).encode()
                + b"\n"
            )
            proc.stdout.push(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "id": "answer",
                            "content": [{"type": "text", "text": "Actual user reply"}],
                        },
                    }
                ).encode()
                + b"\n"
            )
            event = await asyncio.wait_for(queue.get(), 1)
            assert event.type == AgentStreamEventType.TEXT_DELTA
            assert event.payload["text"] == "Actual user reply"
            assert native._stdout_generation == generation
            assert native.turn_in_flight is True
            envelope = json.loads(b"".join(proc.stdin.written))
            proc.stdout.push(
                json.dumps(
                    {"type": "result", "subtype": "success", "user_message_uuid": envelope["uuid"]}
                ).encode()
                + b"\n"
            )
            done = await asyncio.wait_for(queue.get(), 1)
            assert done.type == AgentStreamEventType.TURN_COMPLETED
            assert done.turn_id == "user-turn"
            assert done.payload["assistant_text"] == "Actual user reply"
            assert native.turn_in_flight is False
            page = await store.read_since(-1, 100)
            assert [e.type for e in page.events].count(AgentStreamEventType.TURN_COMPLETED) == 1
            assert not any(e.type == AgentStreamEventType.ERROR for e in page.events)
        finally:
            await tailer.stop()


@pytest.mark.asyncio
async def test_claude_turn_marks_the_answer_after_its_last_tool_call(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """A chat app gets the last answer; the web keeps the whole turn."""
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    native = ClaudeNativeSession(_session())
    proc = _FakeProcess(stdout_lines=[])
    monkeypatch.setattr(native, "_build_provider_env", AsyncMock(return_value={"PATH": "/bin"}))
    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )
    tailer = SessionTailer(
        workspace_id="ws-1",
        session_id="sess-1",
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: native.session,
        store=AgentStreamStore("ws-1", "sess-1"),
        native_transport=native,
    )

    def push(record: dict[str, Any]) -> None:
        proc.stdout.push(json.dumps(record).encode() + b"\n")

    async def completed(turn_id: str) -> Any:
        while True:
            event = await asyncio.wait_for(queue.get(), 1)
            if event.type == AgentStreamEventType.TURN_COMPLETED and event.turn_id == turn_id:
                return event

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        queue = await tailer.subscribe()
        try:
            await tailer.send_message("hello", [], client_turn_id="t-1")
            push(
                {
                    "type": "assistant",
                    "message": {
                        "id": "m-1",
                        "content": [
                            {"type": "text", "text": "Reading the report."},
                            {"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {}},
                        ],
                    },
                }
            )
            # A Task sub-agent's own message is its thread's, not the parent's answer.
            push(
                {
                    "type": "assistant",
                    "parent_tool_use_id": "tu-1",
                    "message": {
                        "id": "c-1",
                        "content": [
                            {"type": "text", "text": "Child notes."},
                            {"type": "tool_use", "id": "tu-c", "name": "Read", "input": {}},
                        ],
                    },
                }
            )
            push(
                {
                    "type": "user",
                    "message": {
                        "content": [{"type": "tool_result", "tool_use_id": "tu-1", "content": "ok"}]
                    },
                }
            )
            push(
                {
                    "type": "assistant",
                    "message": {
                        "id": "m-2",
                        "content": [{"type": "text", "text": "Done: 3 fixes."}],
                    },
                }
            )
            envelope = json.loads(proc.stdin.written[-1])
            push({"type": "result", "subtype": "success", "user_message_uuid": envelope["uuid"]})
            done = await completed("t-1")
            assert "Reading the report." in done.payload["assistant_text"]
            assert "Child notes." not in done.payload["assistant_text"]
            assert done.payload["final_text"] == "Done: 3 fixes."
            child = [
                e
                for e in (await tailer.store.read_since(-1, 100)).events
                if e.payload.get("subagent_thread") == "tu-1"
            ]
            assert {e.type for e in child} >= {
                AgentStreamEventType.TEXT_DELTA,
                AgentStreamEventType.TOOL_CALL_STARTED,
            }

            # No tool call: the answer is the whole text, so no second copy.
            await tailer.send_message("again", [], client_turn_id="t-2")
            push(
                {
                    "type": "assistant",
                    "message": {"id": "m-3", "content": [{"type": "text", "text": "Hi."}]},
                }
            )
            envelope = json.loads(proc.stdin.written[-1])
            push({"type": "result", "subtype": "success", "user_message_uuid": envelope["uuid"]})
            done = await completed("t-2")
            assert done.payload["assistant_text"] == "Hi."
            assert "final_text" not in done.payload
        finally:
            await tailer.stop()


class _BlockingSubmitTransport:
    def __init__(self, *, fail: bool = False) -> None:
        self._started = True
        self.turn_in_flight = False
        self.last_error = None
        self.exit_error = None
        self.eof_is_fatal = False
        self.keep_alive_when_idle = False
        self.fail = fail
        self.calls = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def start(self) -> None:
        self._started = True

    async def send_message(self, text: str, images: List[bytes]) -> None:
        self.calls += 1
        self.turn_in_flight = True
        self.entered.set()
        await self.release.wait()
        if self.fail:
            self.turn_in_flight = False
            raise RuntimeError("provider rejected")

    async def read_line(self) -> None:
        await asyncio.Event().wait()

    async def stop(self) -> None:
        self.turn_in_flight = False

    async def cancel_active_turn(self) -> None:
        self.turn_in_flight = False


@pytest.mark.asyncio
async def test_tailer_cancel_waits_for_provider_submit_without_rejecting_turn(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )
    session = _session(AgentType.CLAUDE)
    transport = _BlockingSubmitTransport()
    store = AgentStreamStore(session.workspace_id, session.id)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=cast(Any, transport),
    )
    send = asyncio.create_task(tailer.send_message("hello", [], "turn-accepted"))
    try:
        await asyncio.wait_for(transport.entered.wait(), 1)
        for _ in range(3):
            send.cancel()
            await asyncio.sleep(0)
            assert not send.done()
        transport.release.set()
        await asyncio.wait_for(send, 1)
        page = await store.read_since(-1, 100)
        assert [(event.type, event.turn_id) for event in page.events] == [
            (AgentStreamEventType.TURN_STARTED, "turn-accepted")
        ]
        assert transport.calls == 1
        assert tailer._active_turn_id == "turn-accepted"
        assert transport.turn_in_flight is True
    finally:
        transport.release.set()
        await tailer.stop()
        if not send.done():
            send.cancel()
            await asyncio.gather(send, return_exceptions=True)


@pytest.mark.asyncio
async def test_tailer_cancel_waits_for_provider_rejection_and_terminalizes_turn(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )
    session = _session(AgentType.CLAUDE)
    transport = _BlockingSubmitTransport(fail=True)
    store = AgentStreamStore(session.workspace_id, session.id)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=cast(Any, transport),
    )
    send = asyncio.create_task(tailer.send_message("hello", [], "turn-rejected"))
    try:
        await asyncio.wait_for(transport.entered.wait(), 1)
        send.cancel()
        await asyncio.sleep(0)
        assert not send.done()
        transport.release.set()
        with pytest.raises(RuntimeError, match="provider rejected"):
            await asyncio.wait_for(send, 1)
        page = await store.read_since(-1, 100)
        assert [event.type for event in page.events] == [
            AgentStreamEventType.TURN_STARTED,
            AgentStreamEventType.ERROR,
            AgentStreamEventType.TURN_COMPLETED,
        ]
        assert page.events[-1].turn_id == "turn-rejected"
        assert page.events[-1].payload["status"] == "failed"
        assert tailer._active_turn_id is None
        assert transport.calls == 1
    finally:
        transport.release.set()
        await tailer.stop()
        if not send.done():
            send.cancel()
            await asyncio.gather(send, return_exceptions=True)


@pytest.mark.asyncio
async def test_tailer_cancel_during_rejection_terminal_publish_still_settles(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )
    session = _session(AgentType.CLAUDE)
    transport = _BlockingSubmitTransport(fail=True)
    store = AgentStreamStore(session.workspace_id, session.id)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=cast(Any, transport),
    )
    publish_entered = asyncio.Event()
    publish_release = asyncio.Event()
    original_append = tailer._store.append

    async def blocked_append(event: Any) -> Any:
        if event.type == AgentStreamEventType.ERROR and not publish_entered.is_set():
            publish_entered.set()
            await publish_release.wait()
        return await original_append(event)

    monkeypatch.setattr(tailer._store, "append", blocked_append)
    send = asyncio.create_task(tailer.send_message("hello", [], "turn-rejected"))
    try:
        await asyncio.wait_for(transport.entered.wait(), 1)
        send.cancel()
        await asyncio.sleep(0)
        assert not send.done()
        transport.release.set()
        await asyncio.wait_for(publish_entered.wait(), 1)
        send.cancel()
        await asyncio.sleep(0)
        assert not send.done()
        publish_release.set()
        with pytest.raises(RuntimeError, match="provider rejected"):
            await asyncio.wait_for(send, 1)
        page = await store.read_since(-1, 100)
        assert [event.type for event in page.events] == [
            AgentStreamEventType.TURN_STARTED,
            AgentStreamEventType.ERROR,
            AgentStreamEventType.TURN_COMPLETED,
        ]
        assert page.events[-1].turn_id == "turn-rejected"
        assert page.events[-1].payload["status"] == "failed"
        assert tailer._active_turn_id is None
    finally:
        transport.release.set()
        publish_release.set()
        await tailer.stop()
        if not send.done():
            send.cancel()
            await asyncio.gather(send, return_exceptions=True)


@pytest.mark.asyncio
async def test_rejected_submit_terminal_write_failure_wakes_completion_waiters(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )
    session = _session(AgentType.CLAUDE)
    store = AgentStreamStore(session.workspace_id, session.id)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=cast(Any, _BlockingSubmitTransport()),
    )
    completion_queue: asyncio.Queue[AgentStreamEvent] = asyncio.Queue(maxsize=1)
    tailer._completion_subscribers.add(completion_queue)

    async def fail_append(_event: AgentStreamEvent) -> AgentStreamEvent:
        raise OSError("disk full")

    monkeypatch.setattr(tailer._store, "append", fail_append)
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=session.agent_type,
        run_epoch=1,
        turn_id="turn-rejected",
    )
    completed = ctx.event(AgentStreamEventType.TURN_COMPLETED, {"status": "failed"})
    try:
        with pytest.raises(OSError, match="disk full"):
            await tailer._publish_delivery_rejection_event(completed)
        volatile = completion_queue.get_nowait()
        assert volatile.type == AgentStreamEventType.TURN_COMPLETED
        assert volatile.stream_sequence == -1
        assert volatile.turn_id == "turn-rejected"
        assert volatile.payload["_hub_volatile_terminal_failure"] is True
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_rejected_submit_waits_for_inflight_text_flush_before_terminal_event(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )
    session = _session(AgentType.CLAUDE)
    store = AgentStreamStore(session.workspace_id, session.id)
    tailer = SessionTailer(
        workspace_id=session.workspace_id,
        session_id=session.id,
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: session,
        store=store,
        native_transport=cast(Any, _BlockingSubmitTransport()),
    )
    ctx = NormalizeContext(
        session_id=session.id,
        tab_id=session.tab_id,
        agent_type=session.agent_type,
        run_epoch=1,
        turn_id="turn-flush",
    )
    first_text = ctx.event(
        AgentStreamEventType.TEXT_DELTA,
        {"text": "first"},
        message_id="turn-flush:text:first",
    )
    second_text = ctx.event(
        AgentStreamEventType.TEXT_DELTA,
        {"text": "second"},
        message_id="turn-flush:text:second",
    )
    # Keep both text events buffered; otherwise the first coalescable event
    # flushes immediately as the leading edge.
    tailer._coalescer._last_flush_at = asyncio.get_running_loop().time()
    assert await tailer._coalescer.handle(first_text)
    assert await tailer._coalescer.handle(second_text)

    first_entered = asyncio.Event()
    first_release = asyncio.Event()
    second_entered = asyncio.Event()
    second_release = asyncio.Event()
    original_persist = tailer._persist_and_fanout
    text_count = 0

    async def blocked_persist(event: Any) -> None:
        nonlocal text_count
        if event.type == AgentStreamEventType.TEXT_DELTA:
            text_count += 1
            if text_count == 1:
                first_entered.set()
                await first_release.wait()
            elif text_count == 2:
                second_entered.set()
                await second_release.wait()
        await original_persist(event)

    monkeypatch.setattr(tailer._coalescer, "_on_flush", blocked_persist)
    flush_task = asyncio.create_task(tailer._coalescer.flush_async())
    rejection = asyncio.create_task(
        tailer._publish_delivery_rejection_event(
            ctx.event(AgentStreamEventType.ERROR, {"message": "failed"})
        )
    )
    try:
        await asyncio.wait_for(first_entered.wait(), 1)
        await asyncio.sleep(0)
        assert not rejection.done()
        first_release.set()
        await asyncio.wait_for(second_entered.wait(), 1)
        await asyncio.sleep(0)
        assert not rejection.done()
        second_release.set()
        await asyncio.wait_for(asyncio.gather(flush_task, rejection), 1)
        page = await store.read_since(-1, 100)
        assert [event.type for event in page.events] == [
            AgentStreamEventType.TEXT_DELTA,
            AgentStreamEventType.TEXT_DELTA,
            AgentStreamEventType.ERROR,
        ]
    finally:
        first_release.set()
        second_release.set()
        await asyncio.gather(flush_task, rejection, return_exceptions=True)
        await tailer.stop()


@pytest.mark.asyncio
async def test_dot_rotation_cancellation_before_submit_releases_provider_guard(
    monkeypatch: MonkeyPatch,
) -> None:
    import claude_hub.services.dot as dot_module

    class FakeDotService:
        def __init__(self) -> None:
            self.rotation_requests: list[tuple[str, str]] = []
            self.associations: list[str] = []
            self.enabled = True

        def is_dot_tab(self, tab_id: Optional[str]) -> bool:
            return self.enabled and tab_id == "tab-1"

        def prepare_turn(self, _text: str, _conversation_id: Optional[str]) -> dot_module.TurnPlan:
            return dot_module.TurnPlan(
                rotate=True,
                new_session=True,
                prepared_generation="prepared-1",
                system_pack="system pack",
                turn_pack="turn pack",
                delivery_id=None,
                delivered_event_ids=[],
            )

        def associate_conversation(
            self, conversation_id: str, *, prepared_generation: str, tab_id: str
        ) -> bool:
            self.associations.append(conversation_id)
            return True

        def clear_conversation_association(self, *_args: Any, **_kwargs: Any) -> bool:
            return True

        def request_rotation(self, *, prepared_generation: str, tab_id: str) -> bool:
            self.rotation_requests.append((prepared_generation, tab_id))
            return True

    fake = FakeDotService()
    monkeypatch.setattr(dot_module, "get_dot_service", lambda: fake)
    native = ClaudeNativeSession(_session(AgentType.CLAUDE))
    entered = asyncio.Event()

    async def blocked_rotation() -> str:
        entered.set()
        await asyncio.Event().wait()
        return "new-conversation"

    monkeypatch.setattr(native, "rotate_conversation", blocked_rotation)
    send = asyncio.create_task(native.send_message("hello", []))
    await asyncio.wait_for(entered.wait(), 1)
    send.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(send, 1)
    assert native.turn_in_flight is False
    assert fake.rotation_requests == [("prepared-1", "tab-1")]
    assert fake.associations == []

    fake.enabled = False
    with patch.object(native, "_spawn_oneshot", AsyncMock()) as spawn:
        await native.send_message("ordinary retry", [])
    assert spawn.await_count == 1


@pytest.mark.asyncio
async def test_dot_prepare_failure_falls_back_to_ordinary_prompt(
    monkeypatch: MonkeyPatch,
) -> None:
    import claude_hub.services.dot as dot_module

    class FailingDotService:
        def is_dot_tab(self, tab_id: Optional[str]) -> bool:
            return tab_id == "tab-1"

        def prepare_turn(self, _text: str, _conversation_id: Optional[str]) -> Any:
            raise RuntimeError("context index unavailable")

    monkeypatch.setattr(dot_module, "get_dot_service", lambda: FailingDotService())
    native = ClaudeNativeSession(_session(AgentType.CLAUDE))
    with patch.object(native, "_spawn_oneshot", AsyncMock()) as spawn:
        await native.send_message("ordinary text", [])
    call_args = spawn.await_args
    assert call_args is not None
    stdin = call_args.args[1]
    content = json.loads(stdin)["message"]["content"]
    text = next(block["text"] for block in content if block.get("type") == "text")
    assert text.endswith("ordinary text")
    assert "You are Dot" not in text
    native.acknowledge_turn_complete()
    assert native.turn_in_flight is False


@pytest.mark.asyncio
async def test_cancelled_dot_prepare_failure_prefers_cancellation_and_releases_guard(
    monkeypatch: MonkeyPatch,
) -> None:
    import threading

    import claude_hub.services.dot as dot_module

    entered = threading.Event()
    release = threading.Event()

    class FailingDotService:
        def is_dot_tab(self, tab_id: Optional[str]) -> bool:
            return tab_id == "tab-1"

        def prepare_turn(self, _text: str, _conversation_id: Optional[str]) -> Any:
            entered.set()
            release.wait(2)
            raise RuntimeError("context index unavailable")

    monkeypatch.setattr(dot_module, "get_dot_service", lambda: FailingDotService())
    native = ClaudeNativeSession(_session(AgentType.CLAUDE))
    send = asyncio.create_task(native.send_message("will cancel", []))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        send.cancel()
        await asyncio.sleep(0)
        assert not send.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(send, 1)
        assert native.turn_in_flight is False
        with patch.object(native, "_spawn_oneshot", AsyncMock()) as spawn:
            await native.send_message("ordinary retry", [])
        assert spawn.await_count == 1
    finally:
        release.set()
        if not send.done():
            send.cancel()
            await asyncio.gather(send, return_exceptions=True)


def test_claude_unknown_stream_event_is_skipped() -> None:
    adapter = ClaudeJsonlAdapter()
    raw = {"type": "stream_event", "event": {"type": "content_block_start", "index": 0}}
    events = adapter.normalize_line(raw, _ctx())
    assert events == []


def test_claude_non_dict_stream_event_is_skipped() -> None:
    adapter = ClaudeJsonlAdapter()
    raw = {"type": "stream_event", "event": None}
    events = adapter.normalize_line(raw, _ctx())
    assert events == []


# ── Codex app-server protocol ───────────────────────────────────────────────


class _FakeStream:
    """A fake asyncio stream backed by an asyncio.Queue.

    ``readline`` blocks until a line is pushed, mirroring real subprocess I/O
    where responses arrive one at a time (after the request future exists).
    """

    def __init__(self, lines: Optional[List[bytes]] = None, eof: bool = False) -> None:
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.written: List[bytes] = []
        self._closed = False
        self._eof = eof
        if lines:
            for line in lines:
                self._queue.put_nowait(line)

    def push(self, line: bytes) -> None:
        self._queue.put_nowait(line)

    async def readline(self) -> bytes:
        # Simulate subprocess I/O latency so request futures are created
        # before the matching response is consumed.
        await asyncio.sleep(0.01)
        return await self._queue.get()

    async def read(self, n: int) -> bytes:
        # Return the next queued chunk.  When the queue is empty:
        #   - if ``eof`` was set (e.g. stderr with no output), return b"" to
        #     signal end-of-stream;
        #   - otherwise block, mirroring a live subprocess whose stdout has
        #     not yet closed.
        # The real transport reads stdout in chunks via ``read(n)`` instead of
        # ``readline()`` to avoid asyncio's 64 KiB line-length limit.
        await asyncio.sleep(0.01)
        if self._queue.empty():
            if self._eof:
                return b""
            return await self._queue.get()
        return await self._queue.get()

    def write(self, data: bytes) -> None:
        self.written.append(data)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self._closed = True


class _FakeProcess:
    def __init__(self, stdout_lines: List[bytes]) -> None:
        self.stdout = _FakeStream(stdout_lines)
        self.stdin = _FakeStream()
        self.stderr = _FakeStream(eof=True)
        self._terminated = False

    async def wait(self) -> int:
        return 0

    def terminate(self) -> None:
        self._terminated = True

    def kill(self) -> None:
        self._terminated = True


def _codex_session() -> CodexNativeSession:
    return CodexNativeSession(_session(AgentType.CODEX))


@pytest.mark.parametrize("revoke", [False, True])
async def test_codex_checks_automatic_admission_after_async_start(
    monkeypatch: MonkeyPatch, revoke: bool
) -> None:
    native = _codex_session()
    native._conversation_id = "original-thread"
    native._conversation_id_verified = True
    native._thread_id = "original-thread"
    revoked = False

    def admit() -> None:
        if revoked:
            raise RuntimeError("automatic continuation was stopped")

    native.require_resumed_conversation("original-thread", before_delivery=admit)
    proc = _FakeProcess(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"turn": {"id": "turn"}}}).encode()
            + b"\n"
        ]
    )

    async def start() -> None:
        nonlocal revoked
        await asyncio.sleep(0)
        revoked = revoke
        native._started = True
        native._process = cast(asyncio.subprocess.Process, proc)
        native._reader_task = asyncio.create_task(native._drain_stdout())

    monkeypatch.setattr(native, "start", start)
    try:
        if revoke:
            with pytest.raises(RuntimeError, match="continuation was stopped"):
                await native._send_text("Please continue.")
            assert proc.stdin.written == []
            assert native._pending_requests == {}
        else:
            await native._send_text("Please continue.")
            requests = _written_requests(proc)
            assert [request["method"] for request in requests] == ["turn/start"]
            assert requests[0]["params"]["threadId"] == "original-thread"
    finally:
        await native.stop()


def _written_requests(proc: _FakeProcess) -> List[Dict[str, Any]]:
    """Parse all JSON-RPC messages written to stdin."""
    out: List[Dict[str, Any]] = []
    for chunk in proc.stdin.written:
        for line in chunk.decode("utf-8").strip().splitlines():
            if line:
                out.append(json.loads(line))
    return out


@pytest.mark.asyncio
async def test_codex_start_passes_selected_environment_to_app_server(
    monkeypatch: MonkeyPatch,
) -> None:
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "th-1"}}}).encode()
            + b"\n",
        ]
    )
    session = _session(AgentType.CODEX)
    native = CodexNativeSession(session)
    spawn = AsyncMock(return_value=proc)

    async def fake_select(provider: str, env: Dict[str, str]) -> Dict[str, str]:
        assert provider == "codex"
        return {**env, "SELECTED_ROUTE": "direct"}

    monkeypatch.setattr(native_module, "select_provider_subprocess_env", fake_select)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    await native.start()

    assert spawn.await_args is not None
    assert spawn.await_args.kwargs["env"]["SELECTED_ROUTE"] == "direct"


@pytest.mark.asyncio
async def test_codex_start_reselects_when_config_changes_between_probe_and_spawn(
    monkeypatch: MonkeyPatch,
) -> None:
    first = _FakeProcess([json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n"])
    second = _FakeProcess(
        [
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 3, "result": {"thread": {"id": "th-2"}}}).encode()
            + b"\n",
        ]
    )
    native = _codex_session()
    fingerprints = MagicMock(side_effect=["old", "old", "new", "new", "new", "new"])
    preflight = AsyncMock(side_effect=[{"ROUTE": "old"}, {"ROUTE": "new"}])
    spawn = AsyncMock(side_effect=[first, second])
    monkeypatch.setattr(native, "_provider_network_fingerprint", fingerprints)
    monkeypatch.setattr(native, "_build_provider_env", preflight)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    await native.start()

    assert first._terminated is True
    assert spawn.await_count == 2
    assert preflight.await_count == 2
    assert spawn.await_args_list[0].kwargs["env"] == {"ROUTE": "old"}
    assert spawn.await_args_list[1].kwargs["env"] == {"ROUTE": "new"}
    assert native._network_config_fingerprint == "new"
    assert native._thread_id == "th-2"


@pytest.mark.asyncio
async def test_codex_initialize_sends_client_info() -> None:
    """initialize must include clientInfo{name, version}."""
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "th-1"}}}).encode()
            + b"\n",
        ]
    )
    sess = _codex_session()
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await sess.start()
    msgs = _written_requests(proc)
    init = next(m for m in msgs if m.get("method") == "initialize")
    params = init["params"]
    assert "clientInfo" in params
    assert params["clientInfo"]["name"]
    assert params["clientInfo"]["version"]


@pytest.mark.asyncio
async def test_codex_sends_initialized_notification_after_initialize() -> None:
    """After initialize response, the client must send an initialized notification."""
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "th-1"}}}).encode()
            + b"\n",
        ]
    )
    sess = _codex_session()
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await sess.start()
    msgs = _written_requests(proc)
    methods = [m.get("method") for m in msgs]
    assert "initialize" in methods
    assert "initialized" in methods
    # initialized must come after initialize and must be a notification (no id).
    init_idx = methods.index("initialize")
    initd_idx = methods.index("initialized")
    assert initd_idx > init_idx
    initd = msgs[initd_idx]
    assert "id" not in initd


@pytest.mark.asyncio
async def test_codex_concurrent_start_is_single_flight() -> None:
    """Tailer startup and a first send may call ``start`` concurrently.

    They must share one app-server and one stdout reader.  Spawning twice
    overwrites ``self._process`` before either reader runs, which makes both
    tasks read the same stream and fails with asyncio's concurrent-reader
    RuntimeError.
    """
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "th-1"}}}).encode()
            + b"\n",
        ]
    )
    sess = _codex_session()
    spawn = AsyncMock(return_value=proc)

    with patch("asyncio.create_subprocess_exec", new=spawn):
        await asyncio.gather(sess.start(), sess.start())

    spawn.assert_awaited_once()
    assert sess._thread_id == "th-1"
    assert sess._reader_task is not None
    assert not sess._reader_task.done()


@pytest.mark.asyncio
async def test_codex_restart_discards_idle_stop_eof_sentinel() -> None:
    """A fresh app-server generation must not consume the prior stop's EOF."""

    def process(thread_id: str, first_request_id: int) -> _FakeProcess:
        return _FakeProcess(
            stdout_lines=[
                json.dumps({"jsonrpc": "2.0", "id": first_request_id, "result": {}}).encode()
                + b"\n",
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": first_request_id + 1,
                        "result": {"thread": {"id": thread_id}},
                    }
                ).encode()
                + b"\n",
            ]
        )

    first = process("th-first", 1)
    second = process("th-first", 3)
    sess = _codex_session()
    spawn = AsyncMock(side_effect=[first, second])

    with patch("asyncio.create_subprocess_exec", new=spawn):
        await sess.start()
        await sess.stop()
        # The cancelled first reader published an EOF to its generation's
        # notification queue. Starting again must replace that queue.
        await sess.start()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sess.read_line(), timeout=0.05)
        await sess.stop()

    assert spawn.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_type", [CodexNativeSession, TraexNativeSession])
async def test_app_server_rotation_uses_provider_assigned_thread_id(
    transport_type,
) -> None:
    persisted: list[str] = []
    agent_type = AgentType.CODEX if transport_type is CodexNativeSession else AgentType.TRAEX
    native = transport_type(_session(agent_type), persisted.append)
    native._started = True
    native._process = MagicMock()
    native._conversation_id = "thread-old"
    native._conversation_id_verified = True
    native._thread_id = "thread-old"
    native._send_request = AsyncMock(
        return_value={"thread": {"id": "thread-provider-new"}, "model": "provider-model"}
    )

    result = await native.rotate_conversation()

    assert result == "thread-provider-new"
    assert native._conversation_id == native._thread_id == "thread-old"
    assert persisted == []
    native.adopt_rotated_conversation(result)
    assert native._conversation_id == native._thread_id == "thread-provider-new"
    assert persisted == ["thread-provider-new"]
    native._send_request.assert_awaited_once_with("thread/start", native._thread_config())


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_type", [CodexNativeSession, TraexNativeSession])
async def test_cold_app_server_rotation_reuses_initial_thread_start(
    transport_type,
    monkeypatch: MonkeyPatch,
) -> None:
    agent_type = AgentType.CODEX if transport_type is CodexNativeSession else AgentType.TRAEX
    persisted: list[str] = []
    native = transport_type(_session(agent_type), persisted.append)
    process = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {"thread": {"id": "initial-provider-thread"}, "model": "model"},
                }
            ).encode()
            + b"\n",
        ]
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    try:
        candidate = await native.rotate_conversation()
        requests = _written_requests(process)
        assert [request["method"] for request in requests].count("thread/start") == 1
        assert candidate == "initial-provider-thread"
        assert native._conversation_id is None and native._thread_id is None
        assert persisted == []
        native.adopt_rotated_conversation(candidate)
        assert native._conversation_id == native._thread_id == "initial-provider-thread"
        assert persisted == ["initial-provider-thread"]
    finally:
        await native.stop()


@pytest.mark.asyncio
async def test_codex_failed_rotation_preserves_old_native_identity() -> None:
    native = _codex_session()
    native._started = True
    native._process = MagicMock()
    native._conversation_id = "thread-old"
    native._conversation_id_verified = True
    native._thread_id = "thread-old"
    request = AsyncMock(side_effect=RuntimeError("thread start rejected"))

    with patch.object(native, "_send_request", request):
        with pytest.raises(RuntimeError, match="thread start rejected"):
            await native.rotate_conversation()

    assert native._conversation_id == "thread-old"
    assert native._thread_id == "thread-old"
    assert native._conversation_id_verified is True


@pytest.mark.asyncio
async def test_codex_thread_start_reads_thread_id_from_result() -> None:
    """thread/start result is {thread: {id, ...}}; read result.thread.id."""
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps(
                {"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "th-abc", "cwd": "/x"}}}
            ).encode()
            + b"\n",
        ]
    )
    sess = _codex_session()
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await sess.start()
    assert sess._thread_id == "th-abc"


@pytest.mark.asyncio
async def test_codex_turn_start_uses_input_array_not_prompt() -> None:
    """turn/start requires {threadId, input:[{type:text,text:...}]}; no prompt field."""
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "th-1"}}}).encode()
            + b"\n",
            json.dumps(
                {"jsonrpc": "2.0", "id": 3, "result": {"turn": {"id": "tu-1", "status": "running"}}}
            ).encode()
            + b"\n",
        ]
    )
    sess = _codex_session()
    # This test asserts the turn/start input-array shape, not the first-turn
    # Hub guidance injection (covered separately); mark guidance as injected.
    sess._hub_runtime_guidance_injected = True
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await sess.start()
        await sess.send_message("hello", [])
    msgs = _written_requests(proc)
    turn = next(m for m in msgs if m.get("method") == "turn/start")
    params = turn["params"]
    assert "prompt" not in params
    assert params["threadId"] == "th-1"
    assert isinstance(params["input"], list)
    assert params["input"][0] == {"type": "text", "text": "hello"}


@pytest.mark.asyncio
async def test_codex_plan_mode_uses_schema_verified_collaboration_mode_payload() -> None:
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {"thread": {"id": "th-1"}, "model": "gpt-5.6"},
                }
            ).encode()
            + b"\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "result": {
                        "data": [
                            {
                                "name": "Default",
                                "mode": "default",
                                "model": None,
                                "reasoning_effort": None,
                            },
                            {
                                "name": "Plan",
                                "mode": "read",
                                "model": None,
                                "reasoning_effort": "medium",
                            },
                        ]
                    },
                }
            ).encode()
            + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 4, "result": {"data": []}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 5, "result": {"turn": {"id": "tu-1"}}}).encode()
            + b"\n",
        ]
    )
    native = _codex_session()

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.start()
        await native.set_mode("plan")
        await native.send_message("inspect only", [])

    messages = _written_requests(proc)
    initialize = next(item for item in messages if item.get("method") == "initialize")
    assert initialize["params"]["capabilities"]["experimentalApi"] is True
    turn = next(item for item in messages if item.get("method") == "turn/start")
    assert turn["params"]["collaborationMode"] == {
        "mode": "read",
        "settings": {
            "model": "gpt-5.6",
            "developer_instructions": None,
            "reasoning_effort": "medium",
        },
    }
    capabilities = native.capabilities()
    assert capabilities.current_mode == "plan"
    assert [item.id for item in capabilities.available_modes] == ["default", "plan"]
    assert capabilities.supports_dynamic_modes is True


@pytest.mark.asyncio
async def test_codex_selected_model_overrides_thread_model_in_default_mode() -> None:
    """CODEX_MODEL in the session env must reach turn/start via
    collaborationMode.settings.model, overriding the thread's own model."""
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {"thread": {"id": "th-1"}, "model": "example-model-419255f2bb4c"},
                }
            ).encode()
            + b"\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "result": {
                        "data": [
                            {
                                "name": "Default",
                                "mode": "default",
                                "model": None,
                                "reasoning_effort": None,
                            },
                            {
                                "name": "Plan",
                                "mode": "plan",
                                "model": None,
                                "reasoning_effort": "medium",
                            },
                        ]
                    },
                }
            ).encode()
            + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 4, "result": {"data": []}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 5, "result": {"turn": {"id": "tu-1"}}}).encode()
            + b"\n",
        ]
    )
    session = _session(AgentType.CODEX)
    session.env["CODEX_MODEL"] = "gpt-5.3-codex-spark"
    native = CodexNativeSession(session)

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.start()
        await native.prepare_capabilities()
        await native.send_message("hello", [])

    messages = _written_requests(proc)
    turn = next(item for item in messages if item.get("method") == "turn/start")
    assert turn["params"]["collaborationMode"] == {
        "mode": "default",
        "settings": {
            "model": "gpt-5.3-codex-spark",
            "developer_instructions": None,
        },
    }


@pytest.mark.asyncio
async def test_codex_selected_model_sent_even_without_advertised_preset() -> None:
    """When collaborationMode/list was never run (no presets loaded), a pinned
    CODEX_MODEL must still be sent in default mode so the selection is not
    silently dropped."""
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {"thread": {"id": "th-1"}, "model": "example-model-419255f2bb4c"},
                }
            ).encode()
            + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 3, "result": {"turn": {"id": "tu-1"}}}).encode()
            + b"\n",
        ]
    )
    session = _session(AgentType.CODEX)
    session.env["CODEX_MODEL"] = "gpt-5.4-mini"
    native = CodexNativeSession(session)

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.start()
        await native.send_message("hello", [])

    messages = _written_requests(proc)
    turn = next(item for item in messages if item.get("method") == "turn/start")
    assert turn["params"]["collaborationMode"] == {
        "mode": "default",
        "settings": {
            "model": "gpt-5.4-mini",
            "developer_instructions": None,
        },
    }


@pytest.mark.asyncio
async def test_codex_selected_model_overrides_in_plan_mode() -> None:
    """CODEX_MODEL must override the thread model even when plan mode is
    active, so the picker and mode toggle compose."""
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {"thread": {"id": "th-1"}, "model": "example-model-419255f2bb4c"},
                }
            ).encode()
            + b"\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "result": {
                        "data": [
                            {
                                "name": "Default",
                                "mode": "default",
                                "model": None,
                                "reasoning_effort": None,
                            },
                            {
                                "name": "Plan",
                                "mode": "read",
                                "model": None,
                                "reasoning_effort": "medium",
                            },
                        ]
                    },
                }
            ).encode()
            + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 4, "result": {"data": []}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 5, "result": {"turn": {"id": "tu-1"}}}).encode()
            + b"\n",
        ]
    )
    session = _session(AgentType.CODEX)
    session.env["CODEX_MODEL"] = "gpt-5.4"
    native = CodexNativeSession(session)

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.start()
        await native.set_mode("plan")
        await native.send_message("inspect only", [])

    messages = _written_requests(proc)
    turn = next(item for item in messages if item.get("method") == "turn/start")
    assert turn["params"]["collaborationMode"] == {
        "mode": "read",
        "settings": {
            "model": "gpt-5.4",
            "developer_instructions": None,
            "reasoning_effort": "medium",
        },
    }


@pytest.mark.asyncio
async def test_codex_no_model_selection_falls_back_to_thread_model() -> None:
    """Without CODEX_MODEL the collaboration payload keeps using the thread's
    model (regression guard for the no-selection path)."""
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {"thread": {"id": "th-1"}, "model": "example-model-419255f2bb4c"},
                }
            ).encode()
            + b"\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "result": {
                        "data": [
                            {
                                "name": "Default",
                                "mode": "default",
                                "model": None,
                                "reasoning_effort": None,
                            },
                        ]
                    },
                }
            ).encode()
            + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 4, "result": {"data": []}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 5, "result": {"turn": {"id": "tu-1"}}}).encode()
            + b"\n",
        ]
    )
    native = _codex_session()

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.start()
        await native.prepare_capabilities()
        await native.send_message("hello", [])

    messages = _written_requests(proc)
    turn = next(item for item in messages if item.get("method") == "turn/start")
    assert turn["params"]["collaborationMode"]["settings"]["model"] == "example-model-419255f2bb4c"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selected_model", ["gpt-example-model-c886ad270fea", "gpt-example-model-d050a243e4ed"]
)
async def test_codex_model_switch_via_update_env_takes_effect_next_turn(
    selected_model: str,
) -> None:
    """update_env() mid-session must change the model on the NEXT turn/start,
    and clearing CODEX_MODEL must revert to the thread model.

    Guards the live per-turn read of ``session.env`` in
    ``_selected_model_override`` (the composer model-picker path) against a
    value cached at thread start. The picker writes the whole env via
    switchEnv -> set_env -> update_env; the next turn must reflect it without
    restarting the persistent app-server.
    """
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {"thread": {"id": "th-1"}, "model": "example-model-419255f2bb4c"},
                }
            ).encode()
            + b"\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "result": {
                        "data": [
                            {
                                "name": "Default",
                                "mode": "default",
                                "model": None,
                                "reasoning_effort": None,
                            },
                        ]
                    },
                }
            ).encode()
            + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 4, "result": {"data": []}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 5, "result": {"turn": {"id": "tu-1"}}}).encode()
            + b"\n",
        ]
    )
    native = _codex_session()

    async def _complete_turn(turn_id: str) -> None:
        """Deliver turn/completed and release the guard so the next send runs."""
        proc.stdout.push(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {
                        "threadId": "th-1",
                        "turn": {"id": turn_id, "status": "completed"},
                    },
                }
            ).encode()
            + b"\n"
        )
        notif = await asyncio.wait_for(native.read_line(), timeout=1.0)
        assert notif is not None and notif.get("method") == "turn/completed"
        native.acknowledge_turn_complete()

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.start()
        await native.prepare_capabilities()

        # Turn 1: no selection -> thread model.
        await native.send_message("first", [])
        await _complete_turn("tu-1")

        # Switch model mid-session (the model-picker path).
        native.update_env({"CODEX_MODEL": selected_model})
        proc.stdout.push(
            json.dumps({"jsonrpc": "2.0", "id": 6, "result": {"turn": {"id": "tu-2"}}}).encode()
            + b"\n"
        )
        await native.send_message("second", [])
        await _complete_turn("tu-2")

        # Clear the selection -> revert to the thread model.
        native.update_env({})
        proc.stdout.push(
            json.dumps({"jsonrpc": "2.0", "id": 7, "result": {"turn": {"id": "tu-3"}}}).encode()
            + b"\n"
        )
        await native.send_message("third", [])

    messages = _written_requests(proc)
    turns = [m for m in messages if m.get("method") == "turn/start"]
    assert len(turns) == 3
    assert (
        turns[0]["params"]["collaborationMode"]["settings"]["model"] == "example-model-419255f2bb4c"
    )
    assert turns[1]["params"]["collaborationMode"]["settings"]["model"] == selected_model
    assert (
        turns[2]["params"]["collaborationMode"]["settings"]["model"] == "example-model-419255f2bb4c"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_cls,agent_type,changed_key",
    [
        (CodexNativeSession, AgentType.CODEX, "HTTPS_PROXY"),
        (TraexNativeSession, AgentType.TRAEX, "TRAE_API_BASE_URL"),
    ],
)
async def test_persistent_network_change_restarts_before_accepting_next_turn(
    monkeypatch: MonkeyPatch,
    session_cls: type[CodexNativeSession],
    agent_type: AgentType,
    changed_key: str,
) -> None:
    session = _session(agent_type)
    session.env = {
        "CLAUDE_HUB_PROVIDER_NETWORK_MODE": "inherit",
        changed_key: "https://one.example",
    }
    native = session_cls(session)
    native._started = True
    native._process = cast(asyncio.subprocess.Process, _FakeProcess([]))
    native._network_config_fingerprint = native._provider_network_fingerprint()
    events: List[str] = []

    async def fake_preflight() -> Dict[str, str]:
        events.append("preflight")
        assert not native.turn_in_flight
        return native._build_env()

    async def fake_restart() -> None:
        events.append("restart")
        assert not native.turn_in_flight
        native._network_config_fingerprint = native._provider_network_fingerprint()

    async def fake_send(text: str) -> None:
        events.append("send")
        assert native.turn_in_flight
        native._end_turn()

    monkeypatch.setattr(native, "_build_provider_env", fake_preflight)
    monkeypatch.setattr(native, "restart_for_recovery", fake_restart)
    monkeypatch.setattr(native, "_send_text", fake_send)

    native.update_env(
        {
            "CLAUDE_HUB_PROVIDER_NETWORK_MODE": "inherit",
            changed_key: "https://two.example",
        }
    )
    await native.send_message("next", [])

    assert events == ["preflight", "restart", "send"]


@pytest.mark.asyncio
async def test_persistent_network_change_failure_keeps_old_process_and_rejects_prompt(
    monkeypatch: MonkeyPatch,
) -> None:
    session = _session(AgentType.CODEX)
    session.env = {
        "CLAUDE_HUB_PROVIDER_NETWORK_MODE": "inherit",
        "HTTPS_PROXY": "https://one.example",
    }
    native = CodexNativeSession(session)
    old_process = _FakeProcess([])
    native._started = True
    native._process = cast(asyncio.subprocess.Process, old_process)
    native._network_config_fingerprint = native._provider_network_fingerprint()
    restart = AsyncMock()
    send = AsyncMock()

    async def fail_preflight() -> Dict[str, str]:
        raise native_module.ProviderNetworkError("direct timeout; proxy tcp failure")

    monkeypatch.setattr(native, "_build_provider_env", fail_preflight)
    monkeypatch.setattr(native, "restart_for_recovery", restart)
    monkeypatch.setattr(native, "_send_text", send)
    native.update_env(
        {
            "CLAUDE_HUB_PROVIDER_NETWORK_MODE": "inherit",
            "HTTPS_PROXY": "https://two.example",
        }
    )

    with pytest.raises(native_module.ProviderNetworkError, match="direct timeout"):
        await native.send_message("must not be sent", [])

    assert native._process is old_process
    assert not native.turn_in_flight
    restart.assert_not_awaited()
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_persistent_model_only_change_does_not_restart_network(
    monkeypatch: MonkeyPatch,
) -> None:
    session = _session(AgentType.CODEX)
    session.env = {"CLAUDE_HUB_PROVIDER_NETWORK_MODE": "inherit"}
    native = CodexNativeSession(session)
    native._started = True
    native._process = cast(asyncio.subprocess.Process, _FakeProcess([]))
    native._network_config_fingerprint = native._provider_network_fingerprint()
    restart = AsyncMock()

    async def fake_send(text: str) -> None:
        native._end_turn()

    monkeypatch.setattr(native, "restart_for_recovery", restart)
    monkeypatch.setattr(native, "_send_text", fake_send)

    native.update_env(
        {
            "CLAUDE_HUB_PROVIDER_NETWORK_MODE": "inherit",
            "CODEX_MODEL": "gpt-5.4",
        }
    )
    await native.send_message("next", [])

    restart.assert_not_awaited()


@pytest.mark.asyncio
async def test_codex_notifications_go_to_separate_queue_not_response_futures() -> None:
    """Notifications (no id) must be placed on the notification queue and never
    re-queued ahead of a pending response. The response must resolve its
    matching Future even when notifications arrive first."""
    # Simulate: notification arrives before the response for request id 1.
    proc = _FakeProcess(
        stdout_lines=[
            # initialize response (id=1)
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            # thread/start response (id=2)
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "th-1"}}}).encode()
            + b"\n",
            # turn/start response (id=3)
            json.dumps(
                {"jsonrpc": "2.0", "id": 3, "result": {"turn": {"id": "tu-1", "status": "running"}}}
            ).encode()
            + b"\n",
            # A notification that arrives before any further response.
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": "th-1",
                        "turnId": "tu-1",
                        "itemId": "it-1",
                        "delta": "Hi",
                    },
                }
            ).encode()
            + b"\n",
        ]
    )
    sess = _codex_session()
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await sess.start()
        await sess.send_message("hello", [])
    # The notification must be available on the notification queue.
    notif = await asyncio.wait_for(sess.read_line(), timeout=1.0)
    assert notif is not None
    assert notif["method"] == "item/agentMessage/delta"
    assert notif["params"]["delta"] == "Hi"
    # No pending requests should remain (all responses resolved their futures).
    assert sess._pending_requests == {}


@pytest.mark.asyncio
async def test_codex_response_dispatch_does_not_spin_on_notifications() -> None:
    """If a notification is enqueued, it must not be re-put back in front of a
    pending response. We verify this by checking that a notification arriving
    before the response does not block the response from being resolved."""
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "th-1"}}}).encode()
            + b"\n",
            # Notification arrives BEFORE the turn/start response.
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "turn/started",
                    "params": {"threadId": "th-1", "turn": {"id": "tu-1", "status": "running"}},
                }
            ).encode()
            + b"\n",
            # Now the response for turn/start (id=3).
            json.dumps(
                {"jsonrpc": "2.0", "id": 3, "result": {"turn": {"id": "tu-1", "status": "running"}}}
            ).encode()
            + b"\n",
        ]
    )
    sess = _codex_session()
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await sess.start()
        # send_message awaits the turn/start response; if the notification were
        # re-queued ahead of it, this would time out.
        await asyncio.wait_for(sess.send_message("hello", []), timeout=2.0)
    # The turn/started notification should be on the queue, not lost.
    notif = await asyncio.wait_for(sess.read_line(), timeout=1.0)
    assert notif is not None
    assert notif["method"] == "turn/started"


# ── Turn-in-flight guard ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_claude_second_send_while_turn_in_flight_raises_and_does_not_cancel_first() -> None:
    """A second ``send_message`` while a one-shot turn is in flight must raise
    ``RuntimeError`` and must NOT cancel the first turn's process/reader."""
    sess = _session()
    native = ClaudeNativeSession(sess)

    first_proc = _FakeProcess(stdout_lines=[])
    second_proc = _FakeProcess(stdout_lines=[])
    procs = [first_proc, second_proc]
    calls = {"n": 0}

    async def fake_exec(*args, **kwargs):
        proc = procs[calls["n"]]
        calls["n"] += 1
        return proc

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        # First turn: spawns first_proc; stdout blocks so the turn stays in
        # flight (EOF not yet delivered).
        await native.send_message("first", [])
        assert native._turn_in_flight is True
        assert first_proc._terminated is False

        # Second send while the first turn is still running must raise and
        # must NOT have terminated the first process.
        with pytest.raises(RuntimeError):
            await native.send_message("second", [])
        assert first_proc._terminated is False
        assert native._turn_in_flight is True

        # Deliver EOF to the first process. ``_drain_oneshot_stdout`` puts the
        # EOF sentinel on the queue but does NOT release the turn guard — the
        # consumer (tailer) must acknowledge consumption first.
        first_proc.stdout.push(b"")
        eof = await asyncio.wait_for(native.read_line(), timeout=1.0)
        assert eof is None
        native.acknowledge_turn_complete()
        assert native._turn_in_flight is False

        # A subsequent send must succeed now that the turn is complete.
        await native.send_message("third", [])
        assert native._turn_in_flight is True
        assert calls["n"] == 2


@pytest.mark.asyncio
async def test_cancel_active_turn_terminates_in_flight_oneshot() -> None:
    sess = _session()
    native = ClaudeNativeSession(sess)
    proc = _FakeProcess(stdout_lines=[])
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.send_message("first", [])
        assert native.turn_in_flight is True
        await native.cancel_active_turn()
        assert native.turn_in_flight is False
        assert proc._terminated is True


@pytest.mark.asyncio
async def test_stop_while_turn_in_flight_does_not_surface_cancellation_as_eof() -> None:
    """``stop()`` cancelling a live reader must not look like a provider EOF.

    The cancelled reader's ``finally`` publishes an EOF sentinel to unblock
    consumers, but that sentinel reports *our* cancellation, not the
    provider's end of stream. When it was readable as EOF, the tailer
    synthesized ``provider exited without a completion record`` for a turn
    whose provider had merely been killed — discarding the tail of a turn
    that had in fact already rendered a complete answer.
    """
    native = ClaudeNativeSession(_session())
    proc = _FakeProcess(stdout_lines=[])
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.send_message("first", [])
        assert native.turn_in_flight is True
        # Let the reader reach its blocking stdout read so the cancellation
        # exercises the same EOF-finally path as a real in-flight turn.
        await asyncio.sleep(0.03)
        await native.stop()
        assert proc._terminated is True

    # The reader's farewell is queued — ``stop`` awaited it before returning —
    # but it is retired: it asserts our cancellation, and ``read_line`` only
    # ever yields a sentinel from the live generation. Asserting the stale tag
    # directly pins the invariant, where waiting on ``read_line`` would only
    # have shown that nothing came back within some arbitrary window.
    generation, sentinel = native._stdout_queue.get_nowait()
    assert sentinel is None
    assert generation < native._stdout_generation


@pytest.mark.asyncio
async def test_cancelled_oneshot_eof_does_not_leak_into_next_turn() -> None:
    """The cancelled reader's EOF must not terminate the replacement turn."""
    native = ClaudeNativeSession(_session())
    first = _FakeProcess(stdout_lines=[])
    second = _FakeProcess(stdout_lines=[])
    second_record = {"type": "system", "subtype": "init", "session_id": "second"}

    with patch("asyncio.create_subprocess_exec", side_effect=[first, second]):
        try:
            await native.send_message("first", [])
            # Let the first reader enter its blocking stdout read so cancelling
            # it exercises the same EOF-finally path as a real in-flight turn.
            await asyncio.sleep(0.03)
            await native.cancel_active_turn()

            await native.send_message("second", [])
            second.stdout.push(json.dumps(second_record).encode() + b"\n")

            record = await asyncio.wait_for(native.read_line(), timeout=1.0)
            assert record == second_record
        finally:
            await native.stop()


@pytest.mark.asyncio
async def test_completed_oneshot_eof_does_not_leak_into_next_turn() -> None:
    """A lingering completed reader's EOF must not fail the replacement turn."""
    native = ClaudeNativeSession(_session())
    first = _FakeProcess(stdout_lines=[])
    second = _FakeProcess(stdout_lines=[])
    completed_record = {"type": "result", "subtype": "success"}
    second_record = {"type": "system", "subtype": "init", "session_id": "second"}

    with patch("asyncio.create_subprocess_exec", side_effect=[first, second]):
        try:
            await native.send_message("first", [])
            first.stdout.push(json.dumps(completed_record).encode() + b"\n")
            record = await asyncio.wait_for(native.read_line(), timeout=1.0)
            assert record == completed_record
            # Mirror the tailer releasing the guard as soon as it persists the
            # provider's result, while the one-shot process is still alive.
            native.acknowledge_turn_complete()

            await native.send_message("second", [])
            second.stdout.push(json.dumps(second_record).encode() + b"\n")

            record = await asyncio.wait_for(native.read_line(), timeout=1.0)
            assert record == second_record
        finally:
            await native.stop()


@pytest.mark.asyncio
async def test_stop_does_not_hang_when_stdout_reader_is_blocked() -> None:
    """``stop`` must complete quickly even when the stdout reader is blocked
    on ``readline()``. ``_terminate_process`` cancels the reader task; the
    reader's ``finally`` block must NOT await ``proc.wait()`` on cancellation
    (the process is still alive), or ``stop`` would deadlock until the process
    is killed — which only happens *after* the reader returns."""
    sess = _session()
    native = ClaudeNativeSession(sess)

    # A process whose stdout never produces output (readline blocks forever)
    # and whose ``wait()`` blocks until ``terminate()`` is called.
    terminated = asyncio.Event()

    class _BlockingProc:
        def __init__(self) -> None:
            self.stdout = _FakeStream([])
            self.stdin = _FakeStream()
            self.stderr = _FakeStream()

        async def wait(self) -> int:
            await terminated.wait()
            return 0

        def terminate(self) -> None:
            terminated.set()

        def kill(self) -> None:
            terminated.set()

    proc = _BlockingProc()
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.send_message("hello", [])

    # stop() must return well before the 1s timeout; if the reader's finally
    # block awaited proc.wait(), this would hang until terminate() — but
    # terminate() is only called after the reader returns, so it would
    # deadlock. The 1s guard catches that regression.
    await asyncio.wait_for(native.stop(), timeout=1.0)
    assert native._turn_in_flight is False


@pytest.mark.asyncio
async def test_codex_second_send_before_turn_completed_raises() -> None:
    """For Codex, a second ``send_message`` before ``turn/completed`` must raise
    ``RuntimeError``; after ``turn/completed`` the next send succeeds."""
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "th-1"}}}).encode()
            + b"\n",
            json.dumps(
                {"jsonrpc": "2.0", "id": 3, "result": {"turn": {"id": "tu-1", "status": "running"}}}
            ).encode()
            + b"\n",
        ]
    )
    sess = _session(AgentType.CODEX)
    native = CodexNativeSession(sess)
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.start()
        await native.send_message("first", [])
        assert native._turn_in_flight is True

        # Second send before turn/completed must raise.
        with pytest.raises(RuntimeError):
            await native.send_message("second", [])
        assert native._turn_in_flight is True

        # Deliver turn/completed. ``_drain_stdout`` puts the notification on
        # the queue but does NOT release the turn guard — the consumer (tailer)
        # must acknowledge consumption first.
        proc.stdout.push(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {"threadId": "th-1", "turn": {"id": "tu-1", "status": "completed"}},
                }
            ).encode()
            + b"\n"
        )
        notif = await asyncio.wait_for(native.read_line(), timeout=1.0)
        assert notif is not None and notif.get("method") == "turn/completed"
        native.acknowledge_turn_complete()
        assert native._turn_in_flight is False

        # Next send after turn/completed must succeed.
        proc.stdout.push(
            json.dumps(
                {"jsonrpc": "2.0", "id": 4, "result": {"turn": {"id": "tu-2", "status": "running"}}}
            ).encode()
            + b"\n"
        )
        await native.send_message("third", [])
        assert native._turn_in_flight is True


# ── Atomic send_message guarantees ──────────────────────────────────────────

# A minimal valid PNG (1x1 transparent). Only the magic bytes matter for
# ``_detect_image_mime``; the rest is padding so the file is well-formed.
_VALID_PNG = bytes.fromhex(
    "89504e470d0a1a0a"
    "0000000d49484452"
    "0000000100000001"
    "08060000001f15c4"
    "890000000d494441"
    "54789c6300010000"
    "0500010d0a2db4"
    "0000000049454e44"
    "ae426082"
)


@pytest.mark.asyncio
async def test_invalid_image_resets_turn_guard() -> None:
    """If ``_stage_images`` raises (invalid image bytes), the turn guard must be
    released so a subsequent text-only turn can be sent. The base class
    ``send_message`` except block calls ``_end_turn`` regardless of how the
    subclass failed."""
    native = ClaudeNativeSession(_session())
    invalid = b"not an image"

    # Sending an invalid image must raise ValueError and reset the guard.
    with pytest.raises(ValueError):
        await native.send_message("hello", [invalid])
    assert native._turn_in_flight is False
    assert native._staged_images == []

    # A subsequent text-only turn must succeed (guard was released).
    proc = _FakeProcess(stdout_lines=[])
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.send_message("hello", [])
    assert native._turn_in_flight is True


@pytest.mark.asyncio
async def test_cursor_invalid_image_resets_turn_guard() -> None:
    """If ``_stage_images`` raises (invalid image bytes), the turn guard must
    be released so a subsequent text-only turn can be sent."""
    native = CursorNativeSession(_session(AgentType.CURSOR))
    native._started = True
    native._process = MagicMock(returncode=None, wait=AsyncMock(return_value=0))
    native._acp_session_id = "acp-sid-1"
    native._applied_mode = "agent"
    native._launch_fingerprint = native._configuration_fingerprint()

    with pytest.raises(ValueError):
        await native.send_message("hello", [b"not an image"])
    assert native._turn_in_flight is False
    assert native._staged_images == []

    # A text-only turn must succeed after the failed image send.
    loop = asyncio.get_running_loop()
    try:
        with patch.object(
            native, "_write_request", AsyncMock(return_value=(1, loop.create_future()))
        ):
            await native.send_message("hello", [])
        assert native._turn_in_flight is True
    finally:
        await native.stop()


@pytest.mark.asyncio
async def test_cursor_acp_send_message_delivers_base64_images_and_clears_staging() -> None:
    """Cursor ACP delivers images directly as base64 ``{type: 'image'}`` blocks
    in ``session/prompt`` without writing temporary prompt-ref files."""
    import base64 as _b64

    native = CursorNativeSession(_session(AgentType.CURSOR))
    native._started = True
    native._process = MagicMock(returncode=None, wait=AsyncMock(return_value=0))
    native._acp_session_id = "acp-sid-img"
    native._applied_mode = "agent"
    native._launch_fingerprint = native._configuration_fingerprint()
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
    mock_write = AsyncMock(return_value=(1, fut))
    try:
        with patch.object(native, "_write_request", mock_write):
            await native.send_message("what color?", [_VALID_PNG])
        assert native._staged_images == []
        assert mock_write.await_args is not None
        params = mock_write.await_args.args[1]
        assert params["sessionId"] == "acp-sid-img"
        assert params["prompt"][0] == {
            "type": "image",
            "mimeType": "image/png",
            "data": _b64.b64encode(_VALID_PNG).decode("ascii"),
        }
        assert params["prompt"][1]["type"] == "text"
        assert params["prompt"][1]["text"].endswith("what color?")

        fut.set_result({"id": 1, "result": {"stopReason": "end_turn"}})
        result_rec = await asyncio.wait_for(native.read_line(), timeout=1.0)
        assert result_rec is not None
        assert result_rec["type"] == "result" and result_rec["is_error"] is False
    finally:
        await native.stop()


@pytest.mark.asyncio
async def test_cursor_acp_blocking_question_and_cancel_round_trip() -> None:
    """Cursor ACP ``cursor/ask_question`` blocks in-turn, emits a single
    ``AskQuestion`` approval card, maps option labels/ids in
    ``answer_pending_question``, and resolves cleanly."""
    proc = _FakeProcess(stdout_lines=[])
    native = CursorNativeSession(_session(AgentType.CURSOR))
    native._process = cast(asyncio.subprocess.Process, proc)
    native._started = True
    native._acp_session_id = "acp-sid-q"
    native._turn_in_flight = True

    req = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "cursor/ask_question",
        "params": {
            "toolCallId": "ask-acp-1",
            "title": "Pick approach",
            "questions": [
                {
                    "id": "approach",
                    "prompt": "Which route?",
                    "allowMultiple": False,
                    "options": [
                        {"id": "opt_acp", "label": "Use ACP (Recommended)"},
                        {"id": "opt_cli", "label": "Keep one-shot"},
                    ],
                }
            ],
        },
    }
    await native._handle_server_request(req)
    assert 7 in native._pending_questions

    notif = await asyncio.wait_for(native.read_line(), timeout=1.0)
    assert notif is not None
    adapter = CursorCliTranscriptAdapter()
    ctx = NormalizeContext(
        session_id="sess-q",
        tab_id="tab-q",
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="turn-q",
        main_thread_id="acp-sid-q",
    )
    events = adapter.normalize_line(notif, ctx)
    assert [e.type for e in events] == [
        AgentStreamEventType.TOOL_CALL_STARTED,
        AgentStreamEventType.APPROVAL_REQUIRED,
    ]

    # Duplicate ACP tool_call update for AskQuestion is ignored (no double card).
    dup_events = adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "acp-sid-q",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "ask-acp-1",
                    "title": "Pick approach",
                    "kind": "think",
                    "status": "pending",
                    "rawInput": {"_toolName": "askQuestion", "title": "Pick approach"},
                },
            },
        },
        ctx,
    )
    assert dup_events == []

    # Answer using the display label; CursorSession maps it back to option id.
    consumed = await native.answer_pending_question(
        [{"questionId": "approach", "selected": ["Use ACP (Recommended)"]}],
        expected_call_id="ask-acp-1",
    )
    assert consumed is True
    assert native._pending_questions == {}
    written = _written_requests(proc)
    resp = next(m for m in written if m.get("id") == 7)
    assert resp["result"] == {
        "outcome": {
            "outcome": "answered",
            "answers": [{"questionId": "approach", "selectedOptionIds": ["opt_acp"]}],
        }
    }
    done_notif = await asyncio.wait_for(native.read_line(), timeout=1.0)
    assert done_notif is not None
    done_events = adapter.normalize_line(done_notif, ctx)
    assert [e.type for e in done_events] == [AgentStreamEventType.TOOL_CALL_COMPLETED]


def test_cursor_single_chunk_timestamped_snapshot_reconciles_without_error() -> None:
    """Regression: Cursor CLI ``fe({includeTimestamp: true})`` flushes the
    accumulated message text with ``timestamp_ms`` before ``modelCallCompleted``.
    When a short assistant message arrived in a single delta chunk (e.g.
    post-AskQuestion acknowledgment), the timestamped replay previously failed
    ``matched_chunks >= 2``, doubled ``state.text``, and emitted ``assistant
    final text does not match streamed deltas; cannot safely reconcile``."""
    adapter = CursorCliTranscriptAdapter()
    ctx = NormalizeContext(
        session_id="sess-reconcile",
        tab_id="tab-reconcile",
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="turn-reconcile",
    )
    short_msg = "已在上方列出下一步选项，等待你的选择。"
    ev1 = adapter.normalize_line(
        {
            "type": "assistant",
            "timestamp_ms": 1000,
            "message": {"role": "assistant", "content": [{"type": "text", "text": short_msg}]},
        },
        ctx,
    )
    ev2 = adapter.normalize_line(
        {
            "type": "assistant",
            "timestamp_ms": 1005,
            "message": {"role": "assistant", "content": [{"type": "text", "text": short_msg}]},
        },
        ctx,
    )
    ev3 = adapter.normalize_line(
        {
            "type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": short_msg}]},
        },
        ctx,
    )
    assert [e.type for e in ev1] == [AgentStreamEventType.TEXT_DELTA]
    assert ev2 == []
    assert ev3 == []


def test_cursor_acp_session_updates_and_content_refusal_normalize_cleanly() -> None:
    """ACP ``session/update`` notifications normalize text, thinking, tools with
    diffs, subagent lifecycle, and content-policy refusal hints."""
    from claude_hub.services.agent_stream.providers.cursor import _format_acp_error_text

    adapter = CursorCliTranscriptAdapter()
    ctx = NormalizeContext(
        session_id="sess-acp",
        tab_id="tab-acp",
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="turn-acp",
        main_thread_id="main-sid",
    )
    assert (
        adapter.normalize_line(
            {
                "method": "session/update",
                "params": {
                    "sessionId": "main-sid",
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-1",
                        "title": "`pytest -q`",
                        "kind": "execute",
                        "status": "pending",
                        "rawInput": {"command": "pytest -q"},
                    },
                },
            },
            ctx,
        )
        == []
    )
    started = adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "main-sid",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-1",
                    "status": "in_progress",
                },
            },
        },
        ctx,
    )
    assert len(started) == 1
    assert started[0].type == AgentStreamEventType.TOOL_CALL_STARTED
    assert started[0].payload == {"name": "Shell", "args": {"command": "pytest -q"}}

    completed = adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "main-sid",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-1",
                    "status": "completed",
                    "rawOutput": {"exitCode": 0, "stdout": "1 passed\n", "stderr": ""},
                },
            },
        },
        ctx,
    )
    assert len(completed) == 1
    assert completed[0].type == AgentStreamEventType.TOOL_CALL_COMPLETED
    assert completed[0].payload["status"] == "completed"
    assert completed[0].payload["result"] == "1 passed"

    child_delta = adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "child-sid",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "sub reply"},
                },
            },
        },
        ctx,
    )
    assert len(child_delta) == 1
    assert child_delta[0].payload.get("subagent_thread") == "child-sid"

    refusal = _format_acp_error_text(
        "ActionRequiredError: Unauthorized request. The provider refused to serve this request based on the content"
    )
    assert "content safety filter" in refusal
    assert "not a local login expiry" in refusal


class _InteractiveAcpStream:
    """Line-driven fake stdin/stdout for testing ``CursorSession`` JSON-RPC."""

    def __init__(self, handler: Optional[Any] = None, *, eof: bool = False) -> None:
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.written: List[bytes] = []
        self._handler = handler
        self._eof = eof

    def push_json(self, obj: Dict[str, Any]) -> None:
        self._queue.put_nowait((json.dumps(obj) + "\n").encode("utf-8"))

    def push_eof(self) -> None:
        self._eof = True
        self._queue.put_nowait(b"")

    async def read(self, n: int) -> bytes:
        if self._queue.empty() and self._eof:
            return b""
        return await self._queue.get()

    def write(self, data: bytes) -> None:
        self.written.append(data)
        if self._handler is not None:
            for line in data.decode("utf-8").splitlines():
                if line.strip():
                    self._handler(json.loads(line))

    async def drain(self) -> None:
        await asyncio.sleep(0)


class _InteractiveAcpProc:
    def __init__(self, *, session_id: str = "acp-main-1", exit_code: int = 0) -> None:
        self.session_id = session_id
        self.returncode: Optional[int] = None
        self._exit_code = exit_code
        self.requests: List[Dict[str, Any]] = []
        self.stdout = _InteractiveAcpStream()
        self.stdin = _InteractiveAcpStream(handler=self._on_stdin)
        self.stderr = _InteractiveAcpStream(eof=True)

    def _on_stdin(self, msg: Dict[str, Any]) -> None:
        self.requests.append(msg)
        method = msg.get("method")
        req_id = msg.get("id")
        if req_id is None:
            return
        if method == "initialize":
            self.stdout.push_json(
                {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1}}
            )
        elif method == "session/new":
            self.stdout.push_json(
                {"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": self.session_id}}
            )
        elif method == "session/load":
            sid = msg["params"]["sessionId"]
            self.session_id = sid
            self.stdout.push_json({"jsonrpc": "2.0", "id": req_id, "result": {"modes": {}}})
        elif method in ("session/set_mode", "session/set_model"):
            self.stdout.push_json({"jsonrpc": "2.0", "id": req_id, "result": {}})

    def crash(self, exit_code: int = 1, stderr_msg: str = "fatal crash") -> None:
        self.returncode = exit_code
        self._exit_code = exit_code
        self.stderr._queue.put_nowait(stderr_msg.encode("utf-8"))
        self.stderr.push_eof()
        self.stdout.push_eof()

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = self._exit_code
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 0
        self.stdout.push_eof()

    def kill(self) -> None:
        self.returncode = -9
        self.stdout.push_eof()


@pytest.mark.asyncio
async def test_cursor_acp_tailer_survives_recovery_restart_and_isolates_subagent_threads(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """Regression for MASO Argon P0-1 & P1-1/P1-subthread:
    1. ``restart_for_recovery()`` (triggered e.g. when toggling Plan mode under
       ``solo_mode=True`` or switching ``CURSOR_MODEL``) must NOT trip
       ``SessionTailer._hard_failed`` via premature ``_client_requested_stop``
       clearing or ``_notification_queue`` replacement.
    2. ``session/load`` re-applies ``session/set_model`` so ``store.db``'s old
       ``lastUsedModel`` cannot silently override ``CURSOR_MODEL``.
    3. ``CursorSession.active_thread_id`` stamps child ``session/update`` frames
       with ``subagent_thread`` so child text never pollutes ``final_text``."""
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    sess = _session(AgentType.CURSOR)
    sess.solo_mode = True
    sess.env = {"CURSOR_MODEL": "gemini-example-model-1d11bad5f3fe-high"}
    native = CursorNativeSession(sess)
    monkeypatch.setattr(native, "_build_provider_env", AsyncMock(return_value={"PATH": "/bin"}))
    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )

    proc1 = _InteractiveAcpProc(session_id="acp-main-1")
    proc2 = _InteractiveAcpProc(session_id="acp-main-1")
    procs = [proc1, proc2]
    spawned = {"idx": 0}

    async def fake_spawn(cmd: List[str], env: Dict[str, str]) -> Any:
        p = procs[spawned["idx"]]
        spawned["idx"] += 1
        return p

    monkeypatch.setattr(native, "_spawn_subprocess", fake_spawn)

    store = AgentStreamStore("ws-acp", "sess-acp-tailer")
    tailer = SessionTailer(
        workspace_id="ws-acp",
        session_id="sess-acp-tailer",
        adapter=CursorCliTranscriptAdapter(),
        session_getter=lambda: native.session,
        store=store,
        native_transport=native,
    )
    queue = await tailer.subscribe()
    try:
        # Wait briefly for _run_native to start proc1 and enter read_line().
        for _ in range(40):
            if native._started and native._acp_session_id == "acp-main-1":
                break
            await asyncio.sleep(0.01)
        assert native.active_thread_id == "acp-main-1"

        # Toggle Plan mode while solo_mode=True -> triggers restart_for_recovery().
        await native.set_mode("plan")
        await asyncio.sleep(0.05)

        assert tailer._hard_failed is False
        assert spawned["idx"] == 2
        # Verify proc2 ran session/load AND re-applied session/set_model + session/set_mode(plan).
        methods2 = [r.get("method") for r in proc2.requests]
        assert "session/load" in methods2
        assert "session/set_model" in methods2
        set_model_req = next(r for r in proc2.requests if r.get("method") == "session/set_model")
        assert set_model_req["params"] == {
            "sessionId": "acp-main-1",
            "modelId": "gemini-example-model-1d11bad5f3fe-high",
        }

        # Send a turn on the restarted process and interleave a child subagent frame.
        await tailer.send_message("review this", [], client_turn_id="turn-after-restart")
        ev_started = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert ev_started.type == AgentStreamEventType.TURN_STARTED

        prompt_req = next(r for r in proc2.requests if r.get("method") == "session/prompt")
        proc2.stdout.push_json(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "child-sub-99",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "SUBAGENT SECRET CHATTER "},
                    },
                },
            }
        )
        proc2.stdout.push_json(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "acp-main-1",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "Clean parent answer."},
                    },
                },
            }
        )
        proc2.stdout.push_json(
            {
                "jsonrpc": "2.0",
                "id": prompt_req["id"],
                "result": {"stopReason": "end_turn"},
            }
        )

        collected: List[Any] = []
        while True:
            ev = await asyncio.wait_for(queue.get(), timeout=1.0)
            collected.append(ev)
            if ev.type == AgentStreamEventType.TURN_COMPLETED:
                break

        child_events = [e for e in collected if e.payload.get("subagent_thread") == "child-sub-99"]
        assert len(child_events) == 1
        done_ev = collected[-1]
        assert done_ev.payload["status"] == "completed"
        assert done_ev.payload["assistant_text"] == "Clean parent answer."
        assert "SUBAGENT SECRET CHATTER" not in done_ev.payload["assistant_text"]
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_cursor_acp_crash_orders_error_before_eof_and_dedups_inline_error() -> None:
    """Regression for MASO Argon P1-2 & P2-error:
    1. When ``agent acp`` crashes mid-prompt, the synthetic ``result(is_error=True)``
       record is queued BEFORE the ``None`` EOF sentinel and stale pending
       questions/permissions are cleared.
    2. When an inline ``\\n\\nError: ...`` chunk was already emitted as ``acp_error``,
       a trailing JSON-RPC error response does NOT emit a duplicate ``ERROR`` event."""
    proc = _InteractiveAcpProc(session_id="acp-crash-1")
    native = CursorNativeSession(_session(AgentType.CURSOR))
    native._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]
    native._spawn_subprocess = AsyncMock(return_value=proc)  # type: ignore[method-assign]

    await native.start()
    await native.send_message("trigger crash", [])
    native._pending_questions[99] = {"toolCallId": "stale-q"}
    native._pending_permissions[100] = {"question_id": "permission:100", "choices": {}}

    # Emit inline error chunk, then crash the server before answering session/prompt.
    proc.stdout.push_json(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "acp-crash-1",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "\n\nError: upstream boom"},
                },
            },
        }
    )
    await asyncio.sleep(0.02)
    proc.crash(exit_code=1, stderr_msg="upstream boom")

    records: List[Optional[Dict[str, Any]]] = []
    while True:
        rec = await asyncio.wait_for(native.read_line(), timeout=1.0)
        records.append(rec)
        if rec is None:
            break

    # Both acp_error AND synthetic result arrive BEFORE the None EOF sentinel.
    assert [r.get("type") for r in records[:-1] if isinstance(r, dict)] == ["acp_error", "result"]
    assert native._pending_questions == {}
    assert native._pending_permissions == {}

    adapter = CursorCliTranscriptAdapter()
    ctx = NormalizeContext(
        session_id="sess-err",
        tab_id="tab-err",
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="turn-err",
        main_thread_id="acp-crash-1",
    )
    normalized = []
    for rec in records[:-1]:
        assert rec is not None
        normalized.extend(adapter.normalize_line(rec, ctx))

    # Exactly ONE ERROR event followed by TURN_COMPLETED(status="failed").
    assert [e.type for e in normalized] == [
        AgentStreamEventType.ERROR,
        AgentStreamEventType.TURN_COMPLETED,
    ]
    await native.stop()


def test_cursor_acp_tool_late_diff_cancelled_and_task_dict_preservation() -> None:
    """Regression for MASO Argon P1-tool & P2-permission:
    - ``Edit`` diff arriving only on ``completed`` is carried in ``TOOL_CALL_COMPLETED.payload['args']``;
    - ``status='cancelled'`` closes the tool card as ``status='cancelled'``;
    - ``Task`` structured dict output is preserved as a dict for ``subagentTool.ts``."""
    adapter = CursorCliTranscriptAdapter()
    ctx = NormalizeContext(
        session_id="sess-tools",
        tab_id="tab-tools",
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="turn-tools",
        main_thread_id="main-sid",
    )
    # 1. Edit starts in_progress without diff, completes with diff content.
    ev_start = adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "main-sid",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "edit-1",
                    "kind": "edit",
                    "title": "Edit `foo.py`",
                    "status": "in_progress",
                    "rawInput": {"path": "foo.py"},
                },
            },
        },
        ctx,
    )
    assert len(ev_start) == 1 and ev_start[0].type == AgentStreamEventType.TOOL_CALL_STARTED
    ev_done = adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "main-sid",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "edit-1",
                    "status": "completed",
                    "content": [
                        {
                            "type": "diff",
                            "path": "foo.py",
                            "oldText": "a = 1\n",
                            "newText": "a = 2\n",
                        }
                    ],
                },
            },
        },
        ctx,
    )
    assert len(ev_done) == 1
    assert ev_done[0].payload["args"] == {
        "path": "foo.py",
        "old_string": "a = 1\n",
        "new_string": "a = 2\n",
    }

    # 2. Cancelled tool closes cleanly with status="cancelled".
    adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "main-sid",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "sh-cancel",
                    "kind": "execute",
                    "status": "in_progress",
                    "rawInput": {"command": "sleep 10"},
                },
            },
        },
        ctx,
    )
    ev_cancel = adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "main-sid",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "sh-cancel",
                    "status": "cancelled",
                },
            },
        },
        ctx,
    )
    assert len(ev_cancel) == 1
    assert ev_cancel[0].type == AgentStreamEventType.TOOL_CALL_COMPLETED
    assert ev_cancel[0].payload["status"] == "cancelled"

    # 3. Task structured dict output stays a dict.
    ev_task = adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "main-sid",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "task-1",
                    "status": "completed",
                    "rawInput": {"_toolName": "task", "prompt": "check", "subagentType": "explore"},
                    "rawOutput": {
                        "success": {"conversationSteps": [{"assistantMessage": {"text": "done"}}]}
                    },
                },
            },
        },
        ctx,
    )
    assert [e.type for e in ev_task] == [
        AgentStreamEventType.TOOL_CALL_STARTED,
        AgentStreamEventType.TOOL_CALL_COMPLETED,
    ]
    assert isinstance(ev_task[1].payload["result"], dict)
    assert "success" in ev_task[1].payload["result"]


def test_cursor_legacy_store_migration_merges_wal_and_rejects_symlinks(tmp_path: Path) -> None:
    """Regression for MASO Argon P1-4:
    ``_migrate_legacy_cli_store_for_acp`` merges uncheckpointed SQLite ``-wal``
    frames via online backup, repairs missing ``meta.json``, and refuses
    symlinked target directories."""
    import sqlite3 as _sqlite3

    from claude_hub.services._cursor_verify import _cursor_id_exists, _cwd_hash
    from claude_hub.services.agent_stream.providers.cursor import _migrate_legacy_cli_store_for_acp

    workspace = tmp_path / "repo"
    workspace.mkdir()
    cursor_home = tmp_path / ".cursor"
    sid = "wal-session-123"
    legacy_dir = cursor_home / "chats" / _cwd_hash(str(workspace)) / "legacy-chat"
    legacy_dir.mkdir(parents=True)
    legacy_db = legacy_dir / "store.db"

    # Keep a WAL connection open without checkpointing so the latest row lives only in -wal.
    conn = _sqlite3.connect(str(legacy_db))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE meta (key INTEGER PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, body TEXT)")
        meta_hex = json.dumps({"agentId": sid}).encode("utf-8").hex()
        conn.execute("INSERT INTO meta (key, value) VALUES (0, ?)", (meta_hex,))
        conn.execute("INSERT INTO blobs (id, body) VALUES ('turn-wal', 'uncheckpointed-payload')")
        conn.commit()

        env = {"HOME": str(tmp_path), "CURSOR_HOME": "~/.cursor"}
        assert _migrate_legacy_cli_store_for_acp(sid, str(workspace), env) is True

        migrated_db = cursor_home / "acp-sessions" / sid / "store.db"
        migrated_meta = cursor_home / "acp-sessions" / sid / "meta.json"
        assert migrated_db.is_file()
        assert migrated_meta.is_file()
        with _sqlite3.connect(str(migrated_db)) as check_conn:
            row = check_conn.execute("SELECT body FROM blobs WHERE id='turn-wal'").fetchone()
            assert row == ("uncheckpointed-payload",)

        # Repair missing meta.json on idempotent re-run.
        migrated_meta.unlink()
        assert _migrate_legacy_cli_store_for_acp(sid, str(workspace), env) is True
        assert migrated_meta.is_file()
        assert _cursor_id_exists(sid, str(workspace), home=str(tmp_path)) is True
    finally:
        conn.close()

    # Refuse symlinked target acp-sessions directory.
    evil_root = tmp_path / "evil-config"
    evil_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (evil_root / "acp-sessions").symlink_to(outside)
    assert (
        _migrate_legacy_cli_store_for_acp(
            sid, str(workspace), {"HOME": str(tmp_path), "CURSOR_CONFIG_DIR": str(evil_root)}
        )
        is False
    )


@pytest.mark.asyncio
async def test_cursor_acp_cancel_interrupted_and_cold_rotate_fallback_safety() -> None:
    """Regression for MASO Argon P1-3, P2-1, and P2-2:
    1. Cancelling ``cancel_active_turn()`` mid-wait still clears ``_turn_in_flight``;
    2. Cold ``rotate_conversation()`` when ``session/load`` fails and falls back to
       ``session/new`` does NOT prematurely overwrite ``_conversation_id`` before
       ``adopt_rotated_conversation``;
    3. ``session/request_permission`` includes ``toolCall.content`` details in the
       prompt and marks user rejection as ``status='failed'``."""
    # 1. Interrupted cancel_active_turn releases _turn_in_flight.
    proc_c = _InteractiveAcpProc(session_id="acp-cancel-1")
    native_c = CursorNativeSession(_session(AgentType.CURSOR))
    native_c._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]
    native_c._spawn_subprocess = AsyncMock(return_value=proc_c)  # type: ignore[method-assign]
    native_c.restart_for_recovery = AsyncMock()  # type: ignore[method-assign]

    await native_c.start()
    await native_c.send_message("long work", [])
    assert native_c.turn_in_flight is True

    cancel_task = asyncio.create_task(native_c.cancel_active_turn())
    await asyncio.sleep(0.02)
    cancel_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancel_task
    assert native_c.turn_in_flight is False
    await native_c.stop()

    # 2. Cold rotate_conversation with session/load failure preserves old _conversation_id.
    sess_rot = _session(AgentType.CURSOR)
    sess_rot.agent_session_id = "old-verified-sid"
    sess_rot.agent_session_id_verified = True
    persisted_ids: List[str] = []
    native_r = CursorNativeSession(sess_rot, conversation_id_persist=persisted_ids.append)
    native_r._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]

    proc_r = _InteractiveAcpProc(session_id="fresh-rotated-sid")
    orig_on_stdin = proc_r._on_stdin

    def fail_load(msg: Dict[str, Any]) -> None:
        if msg.get("method") == "session/load":
            proc_r.requests.append(msg)
            proc_r.stdout.push_json(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "error": {"code": -32602, "message": "Session not found"},
                }
            )
            return
        orig_on_stdin(msg)

    proc_r.stdin._handler = fail_load
    native_r._spawn_subprocess = AsyncMock(return_value=proc_r)  # type: ignore[method-assign]

    candidate_sid = await native_r.rotate_conversation()
    assert candidate_sid == "fresh-rotated-sid"
    # Only ONE session/new was sent, and old _conversation_id is untouched until adopt!
    assert [m.get("method") for m in proc_r.requests].count("session/new") == 1
    assert native_r._conversation_id == "old-verified-sid"
    assert persisted_ids == []

    await native_r.discard_rotated_conversation(candidate_sid)
    assert native_r._conversation_id == "old-verified-sid"
    await native_r.stop()

    # 3. Permission prompt detail extraction + reject -> status="failed".
    proc_p = _FakeProcess(stdout_lines=[])
    sess_p = _session(AgentType.CURSOR)
    sess_p.solo_mode = False
    native_p = CursorNativeSession(sess_p)
    native_p._process = cast(asyncio.subprocess.Process, proc_p)
    native_p._started = True
    native_p._acp_session_id = "acp-perm-1"
    native_p._turn_in_flight = True

    await native_p._handle_server_request(
        {
            "jsonrpc": "2.0",
            "id": 21,
            "method": "session/request_permission",
            "params": {
                "sessionId": "acp-perm-1",
                "toolCall": {
                    "toolCallId": "web-1",
                    "title": "Allow web fetch?",
                    "content": [
                        {
                            "type": "content",
                            "content": {"type": "text", "text": "URL: https://example.com/api"},
                        }
                    ],
                },
                "options": [
                    {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                ],
            },
        }
    )
    started_perm = await asyncio.wait_for(native_p.read_line(), timeout=1.0)
    assert started_perm is not None
    adapter = CursorCliTranscriptAdapter()
    ctx = NormalizeContext(
        session_id="sess-p",
        tab_id="tab-p",
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="turn-p",
        main_thread_id="acp-perm-1",
    )
    perm_events = adapter.normalize_line(started_perm, ctx)
    approval_ev = next(e for e in perm_events if e.type == AgentStreamEventType.APPROVAL_REQUIRED)
    assert "URL: https://example.com/api" in approval_ev.payload["questions"][0]["prompt"]

    consumed = await native_p.answer_pending_question(
        [{"questionId": "permission:21", "selected": ["Reject"]}],
        expected_call_id="permission:21",
    )
    assert consumed is True
    completed_perm = await asyncio.wait_for(native_p.read_line(), timeout=1.0)
    assert completed_perm is not None
    comp_events = adapter.normalize_line(completed_perm, ctx)
    assert comp_events[-1].type == AgentStreamEventType.TOOL_CALL_COMPLETED
    assert comp_events[-1].payload["status"] == "failed"


def test_cursor_startup_cleanup_removes_prior_process_temp_files(tmp_path: Path) -> None:
    """``cleanup_cursor_temp_dir`` removes orphaned image temp files left by a
    prior crashed process (single-ownership guarantee at startup)."""
    from claude_hub.services.agent_stream.native import cleanup_cursor_temp_dir

    temp_dir = tmp_path / "tmp" / "cursor-images"
    temp_dir.mkdir(parents=True)
    orphan = temp_dir / "cursor-img-orphan.png"
    orphan.write_bytes(_VALID_PNG)

    with patch(
        "claude_hub.services.agent_stream.native._runtime_home",
        return_value=tmp_path,
    ):
        assert cleanup_cursor_temp_dir() == 1

    assert not orphan.exists()


@pytest.mark.asyncio
async def test_busy_turn_with_images_does_not_leak_staged_images() -> None:
    """When a turn is already in flight, ``send_message`` with images must
    raise ``RuntimeError`` (turn-in-flight) and must NOT leave any images
    staged. The guard check happens before ``_stage_images``."""
    native = ClaudeNativeSession(_session())
    proc = _FakeProcess(stdout_lines=[])

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.send_message("first", [])
    assert native._turn_in_flight is True

    # Second send while the first turn is in flight must raise and must not
    # stage any images.
    with pytest.raises(RuntimeError):
        await native.send_message("second", [_VALID_PNG])
    assert native._staged_images == []
    # The first turn is still in flight; the guard was not cleared.
    assert native._turn_in_flight is True


@pytest.mark.asyncio
async def test_concurrent_sends_do_not_mix_images() -> None:
    """Two ``send_message`` calls (A with images, B text-only) must not leak
    A's images into B's turn. The send lock serializes them; A's images are
    consumed into its envelope and ``_staged_images`` is cleared before B
    runs, so B's subprocess stdin contains no image content blocks."""
    native = ClaudeNativeSession(_session())
    proc_a = _FakeProcess(stdout_lines=[])
    proc_b = _FakeProcess(stdout_lines=[])
    procs = [proc_a, proc_b]
    calls = {"n": 0}

    async def fake_exec(*args, **kwargs):
        proc = procs[calls["n"]]
        calls["n"] += 1
        return proc

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        # A: text + image. Images are consumed into the envelope and
        # ``_staged_images`` is cleared before the subprocess spawns.
        await native.send_message("first", [_VALID_PNG])
        assert native._staged_images == []

        # Complete A's turn so the guard is released for B. The consumer
        # (tailer) must acknowledge the EOF before the guard is released.
        proc_a.stdout.push(b"")
        eof = await asyncio.wait_for(native.read_line(), timeout=1.0)
        assert eof is None
        native.acknowledge_turn_complete()
        assert native._turn_in_flight is False

        # B: text-only. Must not see A's images.
        await native.send_message("second", [])
        assert native._staged_images == []

    # B's stdin must contain only a text block, no image content blocks.
    b_stdin = b"".join(proc_b.stdin.written).decode("utf-8")
    envelope = json.loads(b_stdin)
    content = envelope["message"]["content"]
    assert all(block["type"] == "text" for block in content)
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_failed_image_send_does_not_leak_into_next_turn() -> None:
    """If A's ``send_message`` fails during staging (invalid image), B's
    subsequent text-only turn must not carry A's (rejected) images."""
    native = ClaudeNativeSession(_session())

    # A fails: invalid image raises ValueError; staged images are cleared.
    with pytest.raises(ValueError):
        await native.send_message("first", [b"not an image"])
    assert native._staged_images == []
    assert native._turn_in_flight is False

    # B succeeds with text only; no images are staged.
    proc = _FakeProcess(stdout_lines=[])
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.send_message("second", [])
    assert native._staged_images == []


@pytest.mark.asyncio
async def test_image_only_claude_envelope_contains_image_block() -> None:
    """An image-only turn (empty text, one image) must produce an SDKUserMessage
    envelope with an image content block followed by an (empty) text block."""
    native = ClaudeNativeSession(_session())
    proc = _FakeProcess(stdout_lines=[])

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.send_message("", [_VALID_PNG])

    stdin = b"".join(proc.stdin.written).decode("utf-8")
    envelope = json.loads(stdin)
    content = envelope["message"]["content"]
    assert len(content) == 2
    assert content[0]["type"] == "image"
    assert content[0]["source"]["media_type"] == "image/png"
    assert content[1]["type"] == "text"
    assert content[1]["text"] == ""
    # Staged images must be cleared after being consumed into the envelope.
    assert native._staged_images == []


@pytest.mark.asyncio
async def test_codex_turn_completed_before_response_cleans_up_images() -> None:
    """The app-server may emit turn/completed before the turn/start response
    arrives. The image temp files must be cleaned up by the turn/completed
    handler (which runs first), not leaked because _inflight_images was only
    set after the response."""
    proc = _FakeProcess(
        stdout_lines=[
            # initialize response (id=1)
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            # thread/start response (id=2)
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "th-1"}}}).encode()
            + b"\n",
            # turn/completed notification arrives BEFORE the turn/start response.
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {"threadId": "th-1", "turn": {"id": "tu-1", "status": "completed"}},
                }
            ).encode()
            + b"\n",
            # turn/start response (id=3) — resolves the pending request future.
            json.dumps(
                {"jsonrpc": "2.0", "id": 3, "result": {"turn": {"id": "tu-1", "status": "running"}}}
            ).encode()
            + b"\n",
        ]
    )
    native = _codex_session()

    # Capture the temp file paths that _stage_images creates so we can assert
    # they are deleted after the turn completes.
    captured_paths: List[Path] = []
    original_stage = native._stage_images

    def tracking_stage(images: List[bytes]) -> None:
        original_stage(images)
        captured_paths.extend(native._staged_images)

    native._stage_images = tracking_stage  # type: ignore[assignment]

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await native.start()
        await native.send_message("hello", [_VALID_PNG])

    # The turn/completed notification was queued by _drain_stdout. Consume it
    # and acknowledge completion to release the turn guard (mirrors what the
    # tailer does after processing the turn-end record).
    notif = await asyncio.wait_for(native.read_line(), timeout=1.0)
    assert notif is not None and notif.get("method") == "turn/completed"
    native.acknowledge_turn_complete()

    # The turn/completed handler must have cleaned up the image temp files.
    assert native._inflight_images == []
    assert native._staged_images == []
    for p in captured_paths:
        assert not p.exists(), f"image temp file leaked: {p}"
    # The turn guard is released only after the consumer acknowledges the
    # turn/completed record.
    assert not native._turn_in_flight


@pytest.mark.asyncio
async def test_codex_eof_before_turn_completed_cleans_inflight_images(
    tmp_path: Path,
) -> None:
    """If the persistent app-server dies mid-turn, no ``turn/completed``
    notification will arrive, so the stdout-reader ``finally`` block owns
    cleanup of the localImage temp files.
    """
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "th-1"}}}).encode()
            + b"\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "result": {"turn": {"id": "tu-1", "status": "running"}},
                }
            ).encode()
            + b"\n",
        ]
    )
    native = _codex_session()
    captured_paths: List[Path] = []
    original_stage = native._stage_images

    def tracking_stage(images: List[bytes]) -> None:
        original_stage(images)
        captured_paths.extend(native._staged_images)

    native._stage_images = tracking_stage  # type: ignore[assignment]

    with (
        patch(
            "claude_hub.services.agent_stream.native._runtime_home",
            return_value=tmp_path,
        ),
        patch("asyncio.create_subprocess_exec", return_value=proc),
    ):
        await native.start()
        await native.send_message("hello", [_VALID_PNG])
        assert captured_paths and all(path.exists() for path in captured_paths)

        proc.stdout.push(b"")
        assert await asyncio.wait_for(native.read_line(), timeout=1.0) is None

    assert native._inflight_images == []
    assert native._staged_images == []
    assert all(not path.exists() for path in captured_paths)


def test_codex_image_staging_uses_private_runtime_owned_files(tmp_path: Path) -> None:
    native = _codex_session()
    with patch(
        "claude_hub.services.agent_stream.native._runtime_home",
        return_value=tmp_path,
    ):
        native._stage_images([_VALID_PNG])
        staged = list(native._staged_images)
        temp_dir = tmp_path / "tmp" / "codex-images"

        assert staged and staged[0].parent == temp_dir
        assert temp_dir.stat().st_mode & 0o777 == 0o700
        assert staged[0].stat().st_mode & 0o777 == 0o600

        native._clear_staged_images()

    assert all(not path.exists() for path in staged)


def test_codex_startup_cleanup_removes_prior_process_temp_files(tmp_path: Path) -> None:
    from claude_hub.services.agent_stream.native import cleanup_codex_temp_dir

    temp_dir = tmp_path / "tmp" / "codex-images"
    temp_dir.mkdir(parents=True)
    orphan = temp_dir / "codex-img-orphan.png"
    orphan.write_bytes(_VALID_PNG)

    with patch(
        "claude_hub.services.agent_stream.native._runtime_home",
        return_value=tmp_path,
    ):
        assert cleanup_codex_temp_dir() == 1

    assert not orphan.exists()


# ── Codex server→client question requests (requestUserInput) ────────────────


def _codex_question_request(req_id: int = 42) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "item/tool/requestUserInput",
        "params": {
            "itemId": "it-9",
            "threadId": "th-1",
            "turnId": "tu-1",
            "questions": [
                {
                    "id": "q1",
                    "question": "Pick a color",
                    "options": [{"label": "red"}, {"label": "blue"}],
                }
            ],
        },
    }


@pytest.mark.asyncio
async def test_codex_server_question_request_stashed_and_forwarded() -> None:
    """A server→client request (id + method) must be dispatched as a question,
    not dropped as a response. It is stashed for answering and a synthetic
    notification reaches the tailer queue."""
    proc = _FakeProcess(
        stdout_lines=[
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode() + b"\n",
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"thread": {"id": "th-1"}}}).encode()
            + b"\n",
        ]
    )
    sess = _codex_session()
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await sess.start()
    # Push a blocking question request after startup.
    proc.stdout.push(json.dumps(_codex_question_request()).encode() + b"\n")
    # The synthetic notification must reach the queue (the dispatch fix: a
    # record with both id and method is a server request, not a response).
    notif = await asyncio.wait_for(sess.read_line(), timeout=1.0)
    assert notif is not None
    assert notif["method"] == "item/tool/requestUserInput"
    assert notif["params"]["itemId"] == "it-9"
    # The request was stashed so the answer can be routed back.
    assert 42 in sess._pending_questions
    assert sess._pending_questions[42]["itemId"] == "it-9"


@pytest.mark.asyncio
async def test_codex_all_skipped_question_auto_dismisses() -> None:
    """A request whose questions are ALL skipped by the adapter (e.g. every
    question lacks an id) emits no card, so nothing can answer it and
    the turn would block forever. The transport must auto-answer with
    ``{"answers": {}}`` to unblock, and must NOT stash the request or forward
    a notification (there is no card to resolve)."""
    sess = _codex_session()
    proc = _FakeProcess(stdout_lines=[])
    sess._process = cast(asyncio.subprocess.Process, proc)
    # Every question lacks an id -> zero actionable questions.
    request = _codex_question_request()
    request["params"]["questions"] = [{"question": "Pick?", "options": []}]
    await sess._handle_server_request(request)
    # The dismissal response was written as a JSON-RPC response (not a request).
    resp = next(m for m in _written_requests(proc) if m.get("id") == 42)
    assert "method" not in resp
    assert resp["result"] == {"answers": {}}
    # Nothing stashed and no synthetic notification forwarded.
    assert sess._pending_questions == {}
    assert sess._notification_queue.empty()


@pytest.mark.asyncio
async def test_codex_missing_questions_auto_dismisses() -> None:
    """A request with no ``questions`` field at all is also zero-actionable
    and must be auto-dismissed rather than blocking the turn."""
    sess = _codex_session()
    proc = _FakeProcess(stdout_lines=[])
    sess._process = cast(asyncio.subprocess.Process, proc)
    request = _codex_question_request()
    del request["params"]["questions"]
    await sess._handle_server_request(request)
    resp = next(m for m in _written_requests(proc) if m.get("id") == 42)
    assert resp["result"] == {"answers": {}}
    assert sess._pending_questions == {}
    assert sess._notification_queue.empty()


@pytest.mark.asyncio
async def test_codex_answer_pending_question_sends_jsonrpc_response() -> None:
    """Answering a pending question writes the JSON-RPC response with the
    app-server's ``{answers: {questionId: {answers: [labels]}}}`` shape."""
    sess = _codex_session()
    proc = _FakeProcess(stdout_lines=[])
    sess._process = cast(asyncio.subprocess.Process, proc)
    sess._pending_questions[42] = _codex_question_request()["params"]
    answers = [{"questionId": "q1", "selected": ["red", "blue"]}]
    handled = await sess.answer_pending_question(answers)
    assert handled is True
    msgs = _written_requests(proc)
    resp = next(m for m in msgs if m.get("id") == 42)
    assert "method" not in resp  # a response, not a request
    assert resp["result"] == {"answers": {"q1": {"answers": ["red", "blue"]}}}
    # The pending question is consumed.
    assert sess._pending_questions == {}


@pytest.mark.asyncio
async def test_codex_answer_pending_question_requires_exact_card_call_id() -> None:
    """Reused question ids cannot redirect a retry to a newer request."""
    sess = _codex_session()
    proc = _FakeProcess(stdout_lines=[])
    sess._process = cast(asyncio.subprocess.Process, proc)
    old = _codex_question_request(42)["params"]
    old["itemId"] = "item-old"
    new = _codex_question_request(43)["params"]
    new["itemId"] = "item-new"
    sess._pending_questions[42] = old
    sess._pending_questions[43] = new
    answers = [{"questionId": "q1", "selected": ["red"]}]

    assert await sess.answer_pending_question(answers, expected_call_id="item-old")
    responses = [message for message in _written_requests(proc) if "method" not in message]
    assert [message["id"] for message in responses] == [42]
    assert set(sess._pending_questions) == {43}

    # A delayed retry for the consumed card must not match item-new merely
    # because its question id is also q1.
    assert not await sess.answer_pending_question(answers, expected_call_id="item-old")
    assert set(sess._pending_questions) == {43}
    assert await sess.answer_pending_question(answers, expected_call_id="item-new")
    responses = [message for message in _written_requests(proc) if "method" not in message]
    assert [message["id"] for message in responses] == [42, 43]


@pytest.mark.asyncio
async def test_codex_answer_pending_question_dismissal_empty_answers() -> None:
    """An empty answers list (dismissal) yields ``{"answers": {}}``."""
    sess = _codex_session()
    proc = _FakeProcess(stdout_lines=[])
    sess._process = cast(asyncio.subprocess.Process, proc)
    sess._pending_questions[42] = _codex_question_request()["params"]
    handled = await sess.answer_pending_question([])
    assert handled is True
    resp = next(m for m in _written_requests(proc) if m.get("id") == 42)
    assert resp["result"] == {"answers": {}}


@pytest.mark.asyncio
async def test_codex_answer_pending_question_returns_false_when_none_pending() -> None:
    """With no pending question, the answer is not consumed and nothing is
    written — the caller falls through to normal delivery."""
    sess = _codex_session()
    proc = _FakeProcess(stdout_lines=[])
    sess._process = cast(asyncio.subprocess.Process, proc)
    handled = await sess.answer_pending_question([{"questionId": "q1", "selected": ["red"]}])
    assert handled is False
    assert _written_requests(proc) == []


@pytest.mark.asyncio
async def test_codex_answer_does_not_dismiss_unrelated_pending_question() -> None:
    sess = _codex_session()
    proc = _FakeProcess(stdout_lines=[])
    sess._process = cast(asyncio.subprocess.Process, proc)
    sess._pending_questions[42] = _codex_question_request()["params"]
    assert not await sess.answer_pending_question([{"questionId": "old", "selected": ["red"]}])
    assert 42 in sess._pending_questions
    assert _written_requests(proc) == []


@pytest.mark.asyncio
async def test_codex_unknown_server_request_gets_method_not_found() -> None:
    """An unrecognized server→client request is rejected with method-not-found
    so the app-server does not hang waiting for a response we never send."""
    sess = _codex_session()
    proc = _FakeProcess(stdout_lines=[])
    sess._process = cast(asyncio.subprocess.Process, proc)
    await sess._handle_server_request(
        {"jsonrpc": "2.0", "id": 99, "method": "some/unknown", "params": {}}
    )
    msgs = _written_requests(proc)
    resp = next(m for m in msgs if m.get("id") == 99)
    assert resp["error"]["code"] == -32601
    assert "some/unknown" in resp["error"]["message"]


@pytest.mark.asyncio
async def test_codex_base_answer_pending_question_returns_false() -> None:
    """Providers without a question channel (Claude/Cursor) fall through."""
    claude = ClaudeNativeSession(_session(AgentType.CLAUDE))
    assert await claude.answer_pending_question([{"questionId": "q", "selected": ["a"]}]) is False
    cursor = CursorNativeSession(_session(AgentType.CURSOR))
    assert await cursor.answer_pending_question([{"questionId": "q", "selected": ["a"]}]) is False


@pytest.mark.asyncio
async def test_codex_concurrent_answer_calls_do_not_double_answer() -> None:
    """Two concurrent answer calls must drain a disjoint set of pending
    requests: snapshot+clear before awaiting means exactly one call drains the
    map and no req_id receives more than one response."""
    sess = _codex_session()
    proc = _FakeProcess(stdout_lines=[])
    sess._process = cast(asyncio.subprocess.Process, proc)

    # The real StreamWriter.drain yields to the event loop mid-write; the fake's
    # ``pass`` coroutine does not, which would let one call finish before the
    # other starts. Force a yield so the two calls actually interleave at the
    # drain await — the interleaving the snapshot+clear guard is built for.
    async def _yielding_drain() -> None:
        await asyncio.sleep(0)

    proc.stdin.drain = _yielding_drain  # type: ignore[method-assign]
    sess._pending_questions[42] = _codex_question_request(42)["params"]
    sess._pending_questions[43] = _codex_question_request(43)["params"]
    answers = [{"questionId": "q1", "selected": ["red"]}]
    results = await asyncio.gather(
        sess.answer_pending_question(answers),
        sess.answer_pending_question(answers),
    )
    # Exactly one call consumed the questions; the other fell through.
    assert results.count(True) == 1
    assert results.count(False) == 1
    responses = [m for m in _written_requests(proc) if "method" not in m]
    ids = [m["id"] for m in responses]
    assert sorted(ids) == [42, 43]
    assert len(ids) == len(set(ids))  # no req_id answered twice
    assert sess._pending_questions == {}


@pytest.mark.asyncio
async def test_codex_cancel_active_turn_clears_pending_questions() -> None:
    """Stopping while a question is pending must drop the stale request so the
    next turn's answer is not also sent to a request id the app-server is no
    longer waiting on."""
    sess = _codex_session()
    proc = _FakeProcess(stdout_lines=[])
    sess._process = cast(asyncio.subprocess.Process, proc)
    sess._pending_questions[42] = _codex_question_request()["params"]
    sess._turn_in_flight = True
    sess._thread_id = "thread-real"
    sess._provider_turn_id = "turn-real"

    # Codex 0.160 exposes turn/interrupt and requires both native ids. Its
    # empty response accepts the request; turn/completed confirms execution
    # actually stopped.
    async def confirm_interrupt(_method: str, _params: Dict[str, Any]) -> Dict[str, Any]:
        await sess._handle_notification(
            {"method": "turn/completed", "params": {"turn": {"id": "turn-real"}}}
        )
        return {}

    sess._send_request = AsyncMock(side_effect=confirm_interrupt)  # type: ignore[method-assign]
    await sess.cancel_active_turn()
    sess._send_request.assert_awaited_once_with(  # type: ignore[attr-defined]
        "turn/interrupt",
        {"threadId": "thread-real", "turnId": "turn-real"},
    )
    assert sess._pending_questions == {}
    assert sess._provider_turn_id is None
    assert sess._turn_in_flight is False


@pytest.mark.asyncio
async def test_codex_cancel_filters_late_records_until_completion() -> None:
    sess = _codex_session()
    sess._turn_in_flight = True
    sess._thread_id = "thread-active"
    sess._provider_turn_id = "turn-active"
    proc = _FakeProcess(stdout_lines=[])
    sess._process = cast(asyncio.subprocess.Process, proc)
    sess._send_request = AsyncMock(return_value={})  # type: ignore[method-assign]

    cancellation = asyncio.create_task(sess.cancel_active_turn())
    await asyncio.sleep(0)
    sess._send_request.assert_awaited_once_with(  # type: ignore[attr-defined]
        "turn/interrupt",
        {"threadId": "thread-active", "turnId": "turn-active"},
    )
    await sess._handle_notification(
        {
            "method": "item/agentMessage/delta",
            "params": {"turnId": "turn-active", "delta": "late"},
        }
    )
    assert sess._notification_queue.empty()
    late_question = _codex_question_request()
    late_question["params"]["turnId"] = "turn-active"
    await sess._handle_server_request(late_question)
    assert sess._pending_questions == {}
    rejected = next(message for message in _written_requests(proc) if message.get("id") == 42)
    assert rejected["error"] == {"code": -32600, "message": "turn interrupted"}
    await sess._handle_notification(
        {"method": "turn/completed", "params": {"turn": {"id": "turn-active"}}}
    )
    await asyncio.wait_for(cancellation, timeout=1.0)

    assert sess._notification_queue.empty()
    assert sess._provider_turn_id is None
    assert sess._turn_in_flight is False


@pytest.mark.asyncio
async def test_codex_child_completion_during_interrupt_preserves_turn_images(
    tmp_path: Path,
) -> None:
    sess = _codex_session()
    sess._turn_in_flight = True
    sess._thread_id = "parent-thread"
    sess._provider_turn_id = "parent-turn"
    parent_image = tmp_path / "parent.png"
    parent_image.write_bytes(_VALID_PNG)
    sess._inflight_images = [parent_image]
    sess._send_request = AsyncMock(return_value={})  # type: ignore[method-assign]

    cancellation = asyncio.create_task(sess.cancel_active_turn())
    await asyncio.sleep(0)

    child_completed = {
        "method": "turn/completed",
        "params": {"threadId": "child-thread", "turn": {"id": "child-turn"}},
    }
    await sess._handle_notification(child_completed)
    assert await sess.read_line() == child_completed
    assert not cancellation.done()
    assert parent_image.exists()

    await sess._handle_notification(
        {
            "method": "turn/completed",
            "params": {"threadId": "parent-thread", "turn": {"id": "parent-turn"}},
        }
    )
    await asyncio.wait_for(cancellation, timeout=1.0)
    assert not parent_image.exists()
    assert sess._turn_in_flight is False

    next_image = tmp_path / "next.png"
    next_image.write_bytes(_VALID_PNG)
    sess._provider_turn_id = "next-turn"
    sess._inflight_images = [next_image]
    await sess._handle_notification(
        {
            "method": "turn/completed",
            "params": {"threadId": "parent-thread", "turn": {"id": "parent-turn"}},
        }
    )
    assert sess._inflight_images == [next_image]
    assert next_image.exists()


@pytest.mark.asyncio
async def test_codex_late_cancelled_completion_keeps_next_turn_images(tmp_path: Path) -> None:
    sess = _codex_session()
    sess._turn_in_flight = True
    sess._thread_id = "thread-shared"
    sess._provider_turn_id = "turn-a"
    turn_a_image = tmp_path / "turn-a.png"
    turn_a_image.write_bytes(_VALID_PNG)
    sess._inflight_images = [turn_a_image]

    async def confirm_interrupt(_method: str, _params: Dict[str, Any]) -> Dict[str, Any]:
        await sess._handle_notification(
            {"method": "turn/completed", "params": {"turn": {"id": "turn-a"}}}
        )
        return {}

    sess._send_request = AsyncMock(side_effect=confirm_interrupt)  # type: ignore[method-assign]
    await sess.cancel_active_turn()
    assert not turn_a_image.exists()

    turn_b_image = tmp_path / "turn-b.png"
    turn_b_image.write_bytes(_VALID_PNG)
    sess._provider_turn_id = "turn-b"
    sess._inflight_images = [turn_b_image]
    await sess._handle_notification(
        {"method": "turn/completed", "params": {"turn": {"id": "turn-a"}}}
    )

    assert sess._inflight_images == [turn_b_image]
    assert turn_b_image.exists()


@pytest.mark.asyncio
async def test_codex_interrupt_ack_without_completion_restarts(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(native_module, "_STARTUP_GRACE_S", 0.01)
    sess = _codex_session()
    sess._turn_in_flight = True
    sess._thread_id = "thread-timeout"
    sess._provider_turn_id = "turn-timeout"
    sess._pending_questions[42] = _codex_question_request()["params"]
    sess._send_request = AsyncMock(return_value={})  # type: ignore[method-assign]
    sess.restart_for_recovery = AsyncMock()  # type: ignore[method-assign]

    await sess.cancel_active_turn()

    sess.restart_for_recovery.assert_awaited_once_with()  # type: ignore[attr-defined]
    assert sess._pending_questions == {}
    assert sess._provider_turn_id is None
    assert sess._turn_in_flight is False


@pytest.mark.asyncio
async def test_codex_cancel_completed_turn_does_not_interrupt() -> None:
    """A completion queued before Stop makes the interrupt request unnecessary."""
    sess = _codex_session()
    sess._thread_id = "thread-complete"
    sess._provider_turn_id = "turn-complete"
    sess._turn_in_flight = True
    sess._notification_queue.put_nowait(
        {"method": "turn/completed", "params": {"turn": {"id": "turn-complete"}}}
    )
    sess._send_request = AsyncMock()  # type: ignore[method-assign]

    await sess.cancel_active_turn()

    sess._send_request.assert_not_awaited()  # type: ignore[attr-defined]
    assert sess._provider_turn_id is None
    assert sess._turn_in_flight is False


@pytest.mark.asyncio
async def test_codex_unknown_interrupt_method_restarts_instead_of_reporting_success() -> None:
    """The Codex 0.160 unknown-method response must take recovery, not success."""
    sess = _codex_session()
    sess._turn_in_flight = True
    sess._thread_id = "thread-old"
    sess._provider_turn_id = "turn-old"
    sess._pending_questions[42] = _codex_question_request()["params"]
    real_error = RuntimeError(
        "codex turn/interrupt error: {'code': -32600, "
        "'message': 'Invalid request: unknown variant'}"
    )
    sess._send_request = AsyncMock(side_effect=real_error)  # type: ignore[method-assign]
    sess.restart_for_recovery = AsyncMock()  # type: ignore[method-assign]

    await sess.cancel_active_turn()

    sess.restart_for_recovery.assert_awaited_once_with()  # type: ignore[attr-defined]
    assert sess._pending_questions == {}
    assert sess._provider_turn_id is None
    assert sess._turn_in_flight is False


@pytest.mark.asyncio
async def test_codex_process_exit_during_interrupt_restarts_and_cleans_images(
    tmp_path: Path,
) -> None:
    sess = _codex_session()
    sess._turn_in_flight = True
    sess._thread_id = "thread-exited"
    sess._provider_turn_id = "turn-exited"
    staged = tmp_path / "staged.png"
    inflight = tmp_path / "inflight.png"
    staged.write_bytes(_VALID_PNG)
    inflight.write_bytes(_VALID_PNG)
    sess._staged_images = [staged]
    sess._inflight_images = [inflight]
    sess._send_request = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("codex app-server is not running")
    )
    sess.restart_for_recovery = AsyncMock()  # type: ignore[method-assign]

    await sess.cancel_active_turn()

    sess.restart_for_recovery.assert_awaited_once_with()  # type: ignore[attr-defined]
    assert sess._staged_images == []
    assert sess._inflight_images == []
    assert not staged.exists()
    assert not inflight.exists()
    assert sess._provider_turn_id is None
    assert sess._turn_in_flight is False


def test_parse_ask_question_response() -> None:
    """The composer payload parser returns the answers list for a matching
    payload and ``None`` otherwise (so non-answer text is delivered normally)."""
    payload = json.dumps(
        {"type": "ask_question_response", "answers": [{"questionId": "q1", "selected": ["a"]}]}
    )
    assert parse_ask_question_response(payload) == [{"questionId": "q1", "selected": ["a"]}]
    assert parse_ask_question_response("hello world") is None
    assert parse_ask_question_response("") is None
    assert parse_ask_question_response('{"type": "something_else"}') is None
    assert parse_ask_question_response("{not valid json") is None
    assert parse_ask_question_response('{"type": "ask_question_response"}') is None


# ── Available models (runtime discovery) ────────────────────────────────────

# A representative ``agent --list-models`` payload: ANSI-colored ids/labels,
# ``(default)``/``(current)`` markers, plus a malformed and an empty line.
_SAMPLE_LIST_MODELS = (
    "\x1b[36mauto\x1b[39m \x1b[2m- Auto (default)\x1b[22m\n"
    "\x1b[36mclaude-opus-5-thinking-high\x1b[39m \x1b[2m- Claude Opus 5 1M Thinking\x1b[22m\n"
    "\x1b[36mclaude-opus-5-thinking-max\x1b[39m \x1b[2m- Claude Opus 5 1M Max Thinking\x1b[22m\n"
    "\x1b[36mclaude-opus-4-8-thinking-high\x1b[39m \x1b[2m- Claude Opus 4.8 1M Thinking (current)\x1b[22m\n"
    "malformed line without separator\n"
    "\n"
)


class _FakeListModelsProc:
    """Fake subprocess for the cursor ``--list-models`` probe."""

    def __init__(self, stdout: bytes, communicate_error: Optional[Exception] = None) -> None:
        self._stdout = stdout
        self._communicate_error = communicate_error
        self.killed = False
        self.returncode = 0

    async def communicate(self) -> tuple[bytes, bytes]:
        if self._communicate_error is not None:
            raise self._communicate_error
        return self._stdout, b""

    def kill(self) -> None:
        self.killed = True


@pytest.fixture(autouse=True)
def _clear_models_cache() -> None:
    """Reset the module-level available-models cache between tests."""
    native_module._models_cache.clear()


def test_parse_list_models_strips_ansi_and_markers() -> None:
    """The parser strips ANSI colors and state markers, skips malformed/empty
    lines, and dedupes ids."""
    parsed = {m.id: m.label for m in native_module._parse_list_models(_SAMPLE_LIST_MODELS)}
    assert parsed == {
        "auto": "Auto",
        "claude-opus-5-thinking-high": "Claude Opus 5 1M Thinking",
        "claude-opus-5-thinking-max": "Claude Opus 5 1M Max Thinking",
        "claude-opus-4-8-thinking-high": "Claude Opus 4.8 1M Thinking",
    }


def test_cursor_model_variants_group_into_effort_options() -> None:
    grouped = native_module._group_cursor_model_options(
        native_module._parse_list_models(
            "example-model-419255f2bb4c-low - GPT-5.6 Sol Low\n"
            "example-model-419255f2bb4c-medium - GPT-5.6 Sol\n"
            "example-model-419255f2bb4c-high - GPT-5.6 Sol High\n"
        )
    )

    assert len(grouped) == 1
    assert grouped[0].id == "example-model-419255f2bb4c"
    assert grouped[0].label == "GPT-5.6 Sol"
    assert grouped[0].default_reasoning_effort == "medium"
    assert [
        (item.id, item.provider_model_id) for item in grouped[0].supported_reasoning_efforts
    ] == [
        ("low", "example-model-419255f2bb4c-low"),
        ("medium", "example-model-419255f2bb4c-medium"),
        ("high", "example-model-419255f2bb4c-high"),
    ]


def test_cursor_single_suffix_model_is_not_grouped_without_family_evidence() -> None:
    grouped = native_module._group_cursor_model_options(
        native_module._parse_list_models(
            "claude-4.6-sonnet-medium - Claude Sonnet 4.6 1M\n"
            "claude-4.6-sonnet-medium-thinking - Claude Sonnet 4.6 1M Thinking\n"
        )
    )

    assert [model.id for model in grouped] == [
        "claude-4.6-sonnet-medium",
        "claude-4.6-sonnet-medium-thinking",
    ]
    assert all(not model.supported_reasoning_efforts for model in grouped)


def test_cursor_group_label_removes_effort_before_thinking_suffix() -> None:
    grouped = native_module._group_cursor_model_options(
        native_module._parse_list_models(
            "claude-opus-5-thinking-low - Claude Opus 5 1M Low Thinking\n"
            "claude-opus-5-thinking-high - Claude Opus 5 1M High Thinking\n"
        )
    )

    assert [(model.id, model.label) for model in grouped] == [
        ("claude-opus-5-thinking", "Claude Opus 5 1M Thinking")
    ]


def test_codex_reasoning_effort_overrides_mode_preset() -> None:
    session = _session(AgentType.CODEX)
    session.env = {
        "CODEX_MODEL": "example-model-419255f2bb4c",
        "CODEX_REASONING_EFFORT": "high",
    }
    native = CodexNativeSession(session)
    native._current_mode = ChatMode.PLAN.value
    native._mode_presets[ChatMode.PLAN.value] = {
        "mode": "read",
        "model": None,
        "reasoning_effort": "medium",
    }

    assert native._collaboration_mode_payload() == {
        "mode": "read",
        "settings": {
            "model": "example-model-419255f2bb4c",
            "developer_instructions": None,
            "reasoning_effort": "high",
        },
    }


@pytest.mark.asyncio
async def test_codex_discovers_model_specific_reasoning_efforts() -> None:
    native = _codex_session()
    send_request = AsyncMock(
        return_value={
            "data": [
                {
                    "model": "example-model-419255f2bb4c",
                    "displayName": "example-model-419255f2bb4c",
                    "description": "Agentic coding model",
                    "defaultReasoningEffort": "low",
                    "supportedReasoningEfforts": [
                        {"reasoningEffort": "low", "description": "Fast"},
                        {"reasoningEffort": "high", "description": "Deep"},
                    ],
                }
            ]
        }
    )
    setattr(native, "_send_request", send_request)

    await native._discover_models()

    assert native._available_models[0].label == "example-model-419255f2bb4c"
    assert native._available_models[0].default_reasoning_effort == "low"
    assert [item.id for item in native._available_models[0].supported_reasoning_efforts] == [
        "low",
        "high",
    ]
    assert native.current_reasoning_effort() == "low"


@pytest.mark.asyncio
async def test_codex_model_discovery_follows_pagination() -> None:
    native = _codex_session()
    send_request = AsyncMock(
        side_effect=[
            {
                "data": [{"model": "gpt-first", "displayName": "First"}],
                "nextCursor": "page-2",
            },
            {
                "data": [{"model": "gpt-second", "displayName": "Second"}],
                "nextCursor": None,
            },
        ]
    )
    setattr(native, "_send_request", send_request)

    await native._discover_models()

    assert [model.id for model in native._available_models] == ["gpt-first", "gpt-second"]
    assert send_request.await_args_list == [
        call("model/list", {}),
        call("model/list", {"cursor": "page-2"}),
    ]


@pytest.mark.asyncio
async def test_codex_model_discovery_retries_after_temporary_failure() -> None:
    native = _codex_session()
    send_request = AsyncMock(
        side_effect=[
            RuntimeError("temporary"),
            {"data": [{"model": "gpt-recovered", "displayName": "Recovered"}]},
        ]
    )
    setattr(native, "_send_request", send_request)

    await native._discover_models()
    await native._discover_models()

    assert [model.id for model in native._available_models] == ["gpt-recovered"]
    assert send_request.await_count == 2


@pytest.mark.asyncio
async def test_cursor_prepare_capabilities_populates_models() -> None:
    """``prepare_capabilities`` probes ``agent --list-models`` and surfaces the
    parsed options on the session capabilities."""
    proc = _FakeListModelsProc(_SAMPLE_LIST_MODELS.encode())
    session = CursorNativeSession(_session(AgentType.CURSOR))
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        await session.prepare_capabilities()

    caps = session.capabilities()
    ids = [m.id for m in caps.available_models]
    assert "claude-opus-5-thinking" in ids
    assert "auto" in ids
    labels = {m.id: m.label for m in caps.available_models}
    assert labels["claude-opus-4-8-thinking-high"] == "Claude Opus 4.8 1M Thinking"
    assert labels["auto"] == "Auto"
    opus = next(model for model in caps.available_models if model.id == "claude-opus-5-thinking")
    assert [
        (effort.id, effort.provider_model_id) for effort in opus.supported_reasoning_efforts
    ] == [
        ("high", "claude-opus-5-thinking-high"),
        ("max", "claude-opus-5-thinking-max"),
    ]


@pytest.mark.asyncio
async def test_claude_prepare_capabilities_uses_unique_tab_env_models() -> None:
    session = _session(AgentType.CLAUDE)
    session.env = {
        "ANTHROPIC_MODEL": "model_hub/current",
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "model_hub/current",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "model_hub/sonnet",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "model_hub/haiku",
    }
    native = ClaudeNativeSession(session)

    await native.prepare_capabilities()

    assert [model.id for model in native.capabilities().available_models] == [
        "model_hub/current",
        "model_hub/sonnet",
        "model_hub/haiku",
    ]


@pytest.mark.asyncio
async def test_claude_prepare_capabilities_reloads_updated_tab_env() -> None:
    native = ClaudeNativeSession(
        _session(AgentType.CLAUDE).model_copy(update={"env": {"ANTHROPIC_MODEL": "gateway/first"}})
    )
    await native.prepare_capabilities()

    native.update_env({"ANTHROPIC_MODEL": "gateway/second"})
    await native.prepare_capabilities()

    assert [model.id for model in native.capabilities().available_models] == ["gateway/second"]


@pytest.mark.asyncio
async def test_claude_prepare_capabilities_keeps_static_fallback_without_env() -> None:
    native = ClaudeNativeSession(_session(AgentType.CLAUDE))

    await native.prepare_capabilities()

    assert [model.id for model in native.capabilities().available_models] == (
        native_module._STATIC_MODELS["claude"]
    )


@pytest.mark.asyncio
async def test_cursor_probe_failure_falls_back_to_static() -> None:
    """A probe error returns the curated static list, cached with the short
    negative TTL so recovery is quick."""
    proc = _FakeListModelsProc(b"", communicate_error=OSError("boom"))
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        options = await native_module.available_models_for("cursor")

    assert options
    assert any(model.id == "claude-opus-4-8-thinking-high" for model in options)
    assert all(model.provider_model_id for model in options)
    entry = native_module._models_cache["cursor"]
    assert entry.options is options


@pytest.mark.asyncio
async def test_cursor_stale_catalog_survives_repeated_failures_and_recovers(
    monkeypatch: MonkeyPatch,
) -> None:
    discovered = native_module._parse_list_models(_SAMPLE_LIST_MODELS)
    replacement = native_module._parse_list_models("new-model - New Model")
    outcomes = iter([(discovered, False), ([], True), ([], True), (replacement, False)])

    async def probe():
        return next(outcomes)

    monkeypatch.setattr(native_module, "_probe_cursor_models", probe)
    first = await native_module.model_catalog_for("cursor")
    for _ in range(2):
        native_module._models_cache["cursor"].expires_at = 0
        stale = await native_module.model_catalog_for("cursor")
        assert stale.options is first.options
        assert not stale.metadata_cacheable
    native_module._models_cache["cursor"].expires_at = 0
    recovered = await native_module.model_catalog_for("cursor")
    assert recovered.options is replacement
    assert recovered.metadata_cacheable


@pytest.mark.asyncio
async def test_cursor_nonzero_exit_rejects_partial_output() -> None:
    proc = _FakeListModelsProc(_SAMPLE_LIST_MODELS.encode())
    proc.returncode = 1
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        options, fallback = await native_module._probe_cursor_models()
    assert fallback
    assert [model.id for model in options] == native_module._STATIC_MODELS["cursor"]


@pytest.mark.asyncio
async def test_cursor_probe_timeout_kills_process(monkeypatch: MonkeyPatch) -> None:
    """A hung probe is cancelled after the timeout, the process is killed, and
    the static fallback is returned."""
    monkeypatch.setattr(native_module.settings, "cursor_models_probe_timeout_seconds", 0.1)

    class _SlowProc(_FakeListModelsProc):
        async def communicate(self) -> tuple[bytes, bytes]:
            await asyncio.sleep(0.5)
            return self._stdout, b""

    proc = _SlowProc(_SAMPLE_LIST_MODELS.encode())
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        options = await native_module.available_models_for("cursor")

    assert proc.killed is True
    assert options
    assert any(model.id == "claude-opus-4-8-thinking-high" for model in options)
    assert all(model.provider_model_id for model in options)


@pytest.mark.asyncio
async def test_available_models_caches_single_probe() -> None:
    """Repeated calls within the TTL return the cached list and spawn the probe
    only once."""
    proc = _FakeListModelsProc(_SAMPLE_LIST_MODELS.encode())
    with patch("asyncio.create_subprocess_exec", return_value=proc) as spawn:
        first = await native_module.available_models_for("cursor")
        second = await native_module.available_models_for("cursor")

    assert first is second
    assert spawn.call_count == 1


@pytest.mark.asyncio
async def test_concurrent_probes_dedup() -> None:
    """Concurrent calls within the TTL spawn the probe exactly once (the global
    lock's double-checked checking) and both return the same cached list."""
    proc = _FakeListModelsProc(_SAMPLE_LIST_MODELS.encode())
    with patch("asyncio.create_subprocess_exec", return_value=proc) as spawn:
        results = await asyncio.gather(
            native_module.available_models_for("cursor"),
            native_module.available_models_for("cursor"),
        )

    assert spawn.call_count == 1
    assert results[0] is results[1]


@pytest.mark.asyncio
async def test_probe_cancelled_kills_process() -> None:
    """If the calling task is cancelled mid-probe, the process is killed and
    ``CancelledError`` propagates (no leaked hung probe)."""

    class _BlockingProc(_FakeListModelsProc):
        def __init__(self) -> None:
            super().__init__(b"")
            self._unblock = asyncio.Event()

        async def communicate(self) -> tuple[bytes, bytes]:
            await self._unblock.wait()  # blocks until cancelled
            return self._stdout, b""

    proc = _BlockingProc()

    async def _probe() -> List[Any]:
        return await native_module.available_models_for("cursor")

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        task = asyncio.create_task(_probe())
        await asyncio.sleep(0.05)  # let it block inside communicate()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert proc.killed is True


@pytest.mark.asyncio
async def test_claude_codex_return_static_without_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    """claude/codex have no list-models flag, so they return the curated static
    list without spawning a subprocess."""
    with patch("asyncio.create_subprocess_exec") as spawn:
        claude_opts = await native_module.available_models_for("claude")
        codex_opts = await native_module.available_models_for("codex")

    assert spawn.call_count == 0
    assert [m.id for m in claude_opts] == native_module._STATIC_MODELS["claude"]
    assert [m.id for m in codex_opts] == native_module._STATIC_MODELS["codex"]


@pytest.mark.asyncio
async def test_cursor_acp_parameterized_model_resolution_and_config_options() -> None:
    """Regression for Cursor ACP -32602 ``Invalid model value: gemini-example-model-1d11bad5f3fe-high``:
    ``agent acp`` rejects legacy CLI variant slugs on ``session/set_model`` and
    requires negotiating ``clientCapabilities._meta.parameterizedModelPicker=True``
    plus applying base model IDs and parameter options via
    ``session/set_config_option``."""
    from claude_hub.services.agent_stream.providers.cursor import (
        _parse_cursor_model_spec,
        _resolve_config_option_updates,
    )

    base_ids = {
        "auto-smart",
        "gemini-example-model-1d11bad5f3fe",
        "gemini-example-model-1dd583607df6",
        "grok-4.6",
        "gpt-5.3-codex",
        "claude-opus-4-8",
        "claude-sonnet-4-6",
        "composer-2",
    }
    assert _parse_cursor_model_spec("gemini-example-model-1d11bad5f3fe-high", base_ids) == (
        "gemini-example-model-1d11bad5f3fe",
        {
            "_fast_default": "false",
            "_thinking_default": "false",
            "_context_default": "default",
            "_effort": "high",
        },
    )
    assert _parse_cursor_model_spec("cursor-grok-4.6-high-fast", base_ids) == (
        "grok-4.6",
        {
            "fast": "true",
            "_thinking_default": "false",
            "_context_default": "default",
            "_effort": "high",
        },
    )
    assert _parse_cursor_model_spec("gpt-5.3-codex-xhigh", base_ids) == (
        "gpt-5.3-codex",
        {
            "_fast_default": "false",
            "_thinking_default": "false",
            "_context_default": "default",
            "_effort": "xhigh",
        },
    )
    assert _parse_cursor_model_spec("claude-opus-4-8-thinking-high", base_ids) == (
        "claude-opus-4-8",
        {
            "_fast_default": "false",
            "thinking": "true",
            "_context_default": "default",
            "_effort": "high",
        },
    )
    assert _parse_cursor_model_spec("claude-4.6-sonnet-medium-thinking", base_ids) == (
        "claude-sonnet-4-6",
        {
            "_fast_default": "false",
            "thinking": "true",
            "_context_default": "default",
            "_effort": "medium",
        },
    )
    assert _parse_cursor_model_spec("sonnet-4.6-1m-thinking-high", base_ids) == (
        "claude-sonnet-4-6",
        {
            "_fast_default": "false",
            "thinking": "true",
            "context": "1m",
            "_effort": "high",
        },
    )
    assert _parse_cursor_model_spec("composer-2", base_ids) == (
        "composer-2",
        {
            "_fast_default": "true",
            "_effort_default": "medium",
            "_thinking_default": "false",
            "_context_default": "default",
        },
    )
    assert _parse_cursor_model_spec("composer-2-standard", base_ids) == (
        "composer-2",
        {"fast": "false", "_context_default": "default", "_effort_default": "medium"},
    )
    assert _parse_cursor_model_spec("auto", base_ids) == ("auto-smart", {})
    assert _parse_cursor_model_spec(
        "gemini-example-model-1d11bad5f3fe[reasoning_effort=low]", base_ids
    ) == (
        "gemini-example-model-1d11bad5f3fe",
        {"reasoning_effort": "low"},
    )

    _, grok_xhigh_params = _parse_cursor_model_spec("cursor-grok-4.6-xhigh-fast", base_ids)
    assert _resolve_config_option_updates(
        grok_xhigh_params,
        [
            {
                "id": "effort",
                "currentValue": "medium",
                "options": [
                    {"value": "low"},
                    {"value": "medium"},
                    {"value": "high"},
                    {"value": "max"},
                ],
            },
            {
                "id": "fast",
                "currentValue": "false",
                "options": [{"value": "true"}, {"value": "false"}],
            },
        ],
    ) == [("fast", "true"), ("effort", "max")]

    codex_opts = [
        {
            "id": "reasoning",
            "currentValue": "medium",
            "options": [{"value": "low"}, {"value": "medium"}, {"value": "extra-high"}],
        },
        {
            "id": "fast",
            "currentValue": "true",
            "options": [{"value": "true"}, {"value": "false"}],
        },
    ]
    _, codex_params = _parse_cursor_model_spec("gpt-5.3-codex-xhigh", base_ids)
    assert _resolve_config_option_updates(codex_params, codex_opts) == [
        ("reasoning", "extra-high"),
        ("fast", "false"),
    ]

    class _ParameterizedAcpProc(_InteractiveAcpProc):
        def __init__(self, *, initial_model: str = "gemini-example-model-1d11bad5f3fe") -> None:
            super().__init__(session_id="acp-param-1")
            self.current_model = initial_model
            self.current_effort = "medium"
            self.current_fast = "false"

        def _config_options(self) -> List[Dict[str, Any]]:
            opts: List[Dict[str, Any]] = [
                {
                    "id": "model",
                    "currentValue": self.current_model,
                    "options": [
                        {"value": "auto-smart"},
                        {"value": "gemini-example-model-1d11bad5f3fe"},
                        {"value": "grok-4.6"},
                    ],
                }
            ]
            if self.current_model == "gemini-example-model-1d11bad5f3fe":
                opts.append(
                    {
                        "id": "reasoning_effort",
                        "currentValue": self.current_effort,
                        "options": [
                            {"value": "low"},
                            {"value": "medium"},
                            {"value": "high"},
                        ],
                    }
                )
            elif self.current_model == "grok-4.6":
                opts.extend(
                    [
                        {
                            "id": "effort",
                            "currentValue": self.current_effort,
                            "options": [
                                {"value": "low"},
                                {"value": "medium"},
                                {"value": "high"},
                            ],
                        },
                        {
                            "id": "fast",
                            "currentValue": self.current_fast,
                            "options": [{"value": "true"}, {"value": "false"}],
                        },
                    ]
                )
            return opts

        def _on_stdin(self, msg: Dict[str, Any]) -> None:
            self.requests.append(msg)
            method = msg.get("method")
            req_id = msg.get("id")
            if req_id is None:
                return
            if method == "initialize":
                self.stdout.push_json(
                    {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1}}
                )
            elif method in ("session/new", "session/load"):
                if method == "session/load":
                    self.session_id = msg["params"]["sessionId"]
                self.stdout.push_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "sessionId": self.session_id,
                            "configOptions": self._config_options(),
                            "models": {
                                "currentModelId": self.current_model,
                                "availableModels": [
                                    {"modelId": "auto-smart"},
                                    {"modelId": "gemini-example-model-1d11bad5f3fe"},
                                    {"modelId": "grok-4.6"},
                                ],
                            },
                        },
                    }
                )
            elif method == "session/set_model":
                # Real agent acp rejects CLI legacy variant slugs here with -32602.
                self.stdout.push_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32602,
                            "message": "Invalid params",
                            "data": {"message": f"Invalid model value: {msg['params']['modelId']}"},
                        },
                    }
                )
            elif method == "session/set_config_option":
                cid = msg["params"]["configId"]
                val = msg["params"]["value"]
                if cid == "model":
                    self.current_model = val
                elif cid in ("reasoning_effort", "effort"):
                    self.current_effort = val
                elif cid == "fast":
                    self.current_fast = val
                self.stdout.push_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"configOptions": self._config_options()},
                    }
                )
            elif method == "session/set_mode":
                self.stdout.push_json({"jsonrpc": "2.0", "id": req_id, "result": {}})

    sess = _session(AgentType.CURSOR)
    sess.env = {"CURSOR_MODEL": "gemini-example-model-1d11bad5f3fe-high"}
    proc = _ParameterizedAcpProc(initial_model="gemini-example-model-1d11bad5f3fe")
    native = CursorNativeSession(sess)
    native._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]
    native._spawn_subprocess = AsyncMock(return_value=proc)  # type: ignore[method-assign]

    await native.start()
    try:
        init_req = next(r for r in proc.requests if r.get("method") == "initialize")
        assert init_req["params"]["clientCapabilities"]["_meta"] == {
            "parameterizedModelPicker": True
        }
        cfg_reqs = [r for r in proc.requests if r.get("method") == "session/set_config_option"]
        assert [(r["params"]["configId"], r["params"]["value"]) for r in cfg_reqs] == [
            ("reasoning_effort", "high")
        ]
        assert not any(r.get("method") == "session/set_model" for r in proc.requests)

        # Switching to cursor-grok-4.6-high-fast across a session/load restart
        # updates both base model ("grok-4.6") and parameters ("effort"="high", "fast"="true").
        sess.env["CURSOR_MODEL"] = "cursor-grok-4.6-high-fast"
        proc2 = _ParameterizedAcpProc(initial_model="auto-smart")
        native._spawn_subprocess = AsyncMock(return_value=proc2)  # type: ignore[method-assign]
        await native.restart_for_recovery()
        cfg_reqs2 = [r for r in proc2.requests if r.get("method") == "session/set_config_option"]
        assert [(r["params"]["configId"], r["params"]["value"]) for r in cfg_reqs2] == [
            ("model", "grok-4.6"),
            ("fast", "true"),
            ("effort", "high"),
        ]
    finally:
        await native.stop()


@pytest.mark.asyncio
async def test_cursor_acp_session_load_error_boundary_and_persistence_ordering(
    monkeypatch: MonkeyPatch,
) -> None:
    """1. A post-``session/load`` error (e.g. ``session/set_mode`` failing) must
       NOT be misclassified as a ``session/load`` failure or fall through to
       ``session/new`` to overwrite a verified ``conversation_id``.
    2. On ``session/new``, ``_persist_conversation_id`` runs only AFTER
       ``_ensure_session_model`` and ``_ensure_session_mode`` succeed.
    3. If ``session/set_model`` returns ``-32602`` without ``configOptions``,
       ``start()`` logs a warning and keeps the CLI ``--model`` selection."""
    monkeypatch.setattr(
        "claude_hub.services.agent_stream.providers.cursor._migrate_legacy_cli_store_for_acp",
        lambda *args, **kwargs: None,
    )

    class _ModeFailingAcpProc(_InteractiveAcpProc):
        def _on_stdin(self, msg: Dict[str, Any]) -> None:
            self.requests.append(msg)
            method = msg.get("method")
            req_id = msg.get("id")
            if req_id is None:
                return
            if method == "session/set_mode":
                self.stdout.push_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32603, "message": "mode switch failed"},
                    }
                )
                return
            super()._on_stdin(msg)

    persisted: List[str] = []
    sess = _session(AgentType.CURSOR)
    sess.agent_session_id = "existing-sid-1"
    sess.agent_session_id_verified = True
    proc = _ModeFailingAcpProc(session_id="new-sid-should-not-be-used")
    native = CursorNativeSession(sess, conversation_id_persist=persisted.append)
    native._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]
    native._spawn_subprocess = AsyncMock(return_value=proc)  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="mode switch failed"):
        await native.start()
    methods = [r.get("method") for r in proc.requests]
    assert "session/load" in methods
    assert "session/new" not in methods
    assert native._conversation_id == "existing-sid-1"
    assert persisted == []

    # Fresh session/new whose set_mode fails must not persist new_sid prematurely.
    sess_fresh = _session(AgentType.CURSOR)
    proc_fresh = _ModeFailingAcpProc(session_id="uninitialized-new-sid")
    native_fresh = CursorNativeSession(sess_fresh, conversation_id_persist=persisted.append)
    native_fresh._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]
    native_fresh._spawn_subprocess = AsyncMock(return_value=proc_fresh)  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="mode switch failed"):
        await native_fresh.start()
    assert persisted == []
    assert native_fresh._conversation_id is None


def test_cursor_acp_retry_preload_enables_checkpoint_retries_and_scrubs_node_options() -> None:
    """Regression for ``RetriableError: [resource_exhausted] Error`` aborting
    ACP turns on ``attempt=0``: ``cursor_acp_preload.cjs`` enables
    ``enableAgentRetries=True`` and the SDK's native retry budgets on ``agent-session.ts``'s
    ``agentClient.run`` options via ``Module._load`` (without polluting
    ``Object.prototype``) and scrubs itself from ``NODE_OPTIONS`` so child
    tool shells do not inherit the preload flag."""
    import os
    import shutil
    import subprocess

    from claude_hub.services.agent_stream.providers.cursor import (
        _ACP_PRELOAD_PATH,
        _inject_acp_preload_env,
    )

    assert _ACP_PRELOAD_PATH.is_file()
    existing_opts = '--max-old-space-size=4096 --require="/tmp/path  with  two spaces.cjs"'
    env = _inject_acp_preload_env({"PATH": "/bin", "NODE_OPTIONS": existing_opts})
    assert f"--require={_ACP_PRELOAD_PATH}" in env["NODE_OPTIONS"]
    assert existing_opts in env["NODE_OPTIONS"]
    # Idempotent when already present.
    assert _inject_acp_preload_env(env)["NODE_OPTIONS"] == env["NODE_OPTIONS"]

    node_bin = shutil.which("node")
    if node_bin is None:
        return
    script = """
    const hooks = globalThis.__claudeHubCursorAcpPreload;
    const capturedOpts = [];
    const fakeAgentClient = {
      run(...args) {
        capturedOpts.push(args[10]);
      },
    };
    hooks.patchAgentClient(fakeAgentClient);
    const w = {
      conversationId: "conv-1",
      onConnectionStateChange: () => {},
      onErrorNotRetried: () => {},
    };
    fakeAgentClient.run(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, w);

    const explicitOff = {
      conversationId: "conv-1",
      onConnectionStateChange: () => {},
      onErrorNotRetried: () => {},
      enableAgentRetries: false,
    };
    fakeAgentClient.run(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, explicitOff);

    const frozen = Object.freeze({});
    console.log(JSON.stringify({
      nodeOptionsAfterLoad: process.env.NODE_OPTIONS || "",
      inProtoEnable: "enableAgentRetries" in frozen,
      inProtoMaxRetries: "maxRetries" in frozen,
      wEnable: capturedOpts[0].enableAgentRetries,
      wMaxRetries: capturedOpts[0].maxRetries ?? null,
      explicitOffEnable: capturedOpts[1].enableAgentRetries,
    }));
    """
    # Strip the fake quoted require before spawning node so node only loads _ACP_PRELOAD_PATH.
    test_env = _inject_acp_preload_env(
        {"PATH": "/bin", "NODE_OPTIONS": "--max-old-space-size=4096"}
    )
    run_env = {**os.environ, "NODE_OPTIONS": test_env["NODE_OPTIONS"]}
    out = subprocess.check_output(
        [node_bin, "-e", script, "acp"],
        env=run_env,
        text=True,
    )
    parsed = json.loads(out.strip())
    assert str(_ACP_PRELOAD_PATH) not in parsed["nodeOptionsAfterLoad"]
    assert parsed["nodeOptionsAfterLoad"] == "--max-old-space-size=4096"
    assert parsed["inProtoEnable"] is False
    assert parsed["inProtoMaxRetries"] is False
    assert parsed["wEnable"] is True
    assert parsed["wMaxRetries"] is None
    assert parsed["explicitOffEnable"] is False


def test_cursor_preload_reports_owned_reconnects_and_final_errors() -> None:
    import os
    import shutil
    import subprocess

    from claude_hub.services.agent_stream.providers.cursor_helpers import _inject_acp_preload_env

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node required for the Cursor preload")
    script = r"""
    const assert = require('node:assert/strict');
    const hooks = globalThis.__claudeHubCursorAcpPreload;
    const notifications = [], optionsSeen = [], callbacks = [];
    const failure = Object.assign(new Error('upstream authentication failed'), {
      kind: 'ActionRequiredError', action: 'login', requestId: 'request-1',
      displayInfo: {errorCode: 42, inferenceRequestErrorType: 'AUTHENTICATION'},
      headers: {Authorization: 'must-not-escape'}, cause: {token: 'must-not-escape'},
    });
    const ac = {async run(ctx, b, c, d, e, f, g, h, store, j, opts) {
      optionsSeen.push(opts);
      opts.onConnectionStateChange({state: 'reconnecting', attempt: 2, secret: 'must-not-escape'});
      await new Promise(r => setImmediate(r));
      opts.onConnectionStateChange({state: 'connected'});
      if (store.fail) throw failure;
      return 'ok';
    }};
    class Session {
      constructor(id, fail, canceled=false) {
        this.sessionId=id;
        this.agentStore={fail};
        this.ctx={canceled};
        this.sharedServices={agentClient:ac};
        this.connection={async extNotification(method, params) {
          notifications.push({method, params});
          if (id==='broken-reporting') throw new Error('notification failed');
        }};
      }
      async processPrompt() {
        try {
          return await ac.run(this.ctx,2,3,4,5,6,7,8,this.agentStore,10,{
            onConnectionStateChange: s => callbacks.push([this.sessionId,s.state]),
          });
        } catch(e) { assert.equal(e, failure); return 'failed'; }
      }
    }
    hooks.patchAgentSessionClass(Session);
    (async () => {
      const a=new Session('a',true), b=new Session('b',false);
      assert.deepEqual(await Promise.all([a.processPrompt(),b.processPrompt()]), ['failed','ok']);
      assert.equal(await new Session('cancelled',true,true).processPrompt(), 'failed');
      assert.equal(await new Session('broken-reporting',true).processPrompt(), 'failed');
      const count=notifications.length;
      optionsSeen[0].onConnectionStateChange({state:'reconnecting',attempt:9});
      await new Promise(r => setImmediate(r));
      assert.equal(notifications.length,count); // no late callbacks after turn end
      const errors=notifications.filter(n=>n.params.event==='error');
      assert.deepEqual(errors.map(n=>n.params.sessionId), ['a','broken-reporting']);
      assert.equal(errors[0].params.errorCode,42);
      assert.equal(optionsSeen[0].enableAgentRetries,true);
      assert.equal(optionsSeen[0].maxRetries,undefined);
      assert.equal(callbacks.length,9); // original callback still called, including late event
      assert.equal(JSON.stringify(notifications).includes('must-not-escape'),false);
      assert(notifications.every(n=>n.method==='_claude_hub/cursor_runtime'));
      console.log(JSON.stringify({ok:true,notifications:notifications.length}));
    })().catch(e=>{console.error(e);process.exitCode=1});
    """
    env = _inject_acp_preload_env(dict(os.environ))
    result = subprocess.run(
        [node, "-e", script, "acp"], env=env, capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["ok"] is True


@pytest.mark.asyncio
async def test_cursor_acp_cold_discarded_rotation_recovers_and_preserves_clean_last_error() -> None:
    """Cross-verification regressions:
    1. Cold ``rotate_conversation()`` followed by ``discard_rotated_conversation()``
       leaves ``_acp_session_id is None``; the next ``start()`` / ``send_message()``
       must initialize an active session instead of returning early and raising
       ``cursor acp session is unavailable``.
    2. Handled ``-32602`` on ``session/set_model`` must not leave ``_last_error``
       set on a healthy session.
    3. Sub-agent inline error chunks (``sessionId != _acp_session_id``) must not
       poison the parent turn's ``_turn_error_emitted`` flag."""
    sess = _session(AgentType.CURSOR)
    sess.env = {"CURSOR_MODEL": "unlisted-custom-slug"}
    proc1 = _InteractiveAcpProc(session_id="rotated-sid-1")
    proc2 = _InteractiveAcpProc(session_id="active-sid-2")
    orig_on_stdin2 = proc2._on_stdin

    def reject_set_model(msg: Dict[str, Any]) -> None:
        if msg.get("method") == "session/set_model":
            proc2.requests.append(msg)
            proc2.stdout.push_json(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "error": {"code": -32602, "message": "Invalid model value"},
                }
            )
            return
        orig_on_stdin2(msg)

    proc2.stdin._handler = reject_set_model
    spawned = [proc1, proc2]
    native = CursorNativeSession(sess)
    native._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]
    native._spawn_subprocess = AsyncMock(side_effect=spawned)  # type: ignore[method-assign]

    cand = await native.rotate_conversation()
    assert cand == "rotated-sid-1"
    await native.discard_rotated_conversation(cand)
    assert native._acp_session_id is None

    # Next start() must not early-return with _acp_session_id=None.
    await native.start()
    try:
        assert native._acp_session_id == "active-sid-2"
        assert native.last_error is None

        # Sub-agent inline error chunk must not poison parent _turn_error_emitted.
        await native._handle_notification(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "subagent-child-sid",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "\n\nError: subagent failed"},
                    },
                },
            },
            generation=native._stdout_generation,
        )
        assert native._turn_error_emitted is False
    finally:
        await native.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("load_result", ["rpc_error", "different_id"])
async def test_cursor_acp_failed_resume_preserves_binding(
    monkeypatch: MonkeyPatch, load_result: str
) -> None:
    monkeypatch.setattr(
        "claude_hub.services.agent_stream.providers.cursor._migrate_legacy_cli_store_for_acp",
        lambda *args, **kwargs: None,
    )
    sess = _session(AgentType.CURSOR)
    sess.agent_session_id = "verified-existing-sid"
    sess.agent_session_id_verified = True
    persisted: List[str] = []
    native = CursorNativeSession(sess, conversation_id_persist=persisted.append)
    native._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]
    proc = _InteractiveAcpProc(session_id="replacement-sid")

    def reject_load(msg: Dict[str, Any]) -> None:
        if msg.get("method") != "session/load":
            proc._on_stdin(msg)
            return
        proc.requests.append(msg)
        response: Dict[str, Any] = {"jsonrpc": "2.0", "id": msg["id"]}
        if load_result == "rpc_error":
            response["error"] = {"code": -32602, "message": "Session not found"}
        else:
            response["result"] = {"sessionId": "replacement-sid"}
        proc.stdout.push_json(response)

    proc.stdin._handler = reject_load
    recovered_proc = _InteractiveAcpProc(session_id="unused")
    native._spawn_subprocess = AsyncMock(side_effect=[proc, recovered_proc])  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match=r"session setup failed: .*verified-existing-sid"):
        await native.start()

    native.maybe_capture_conversation_id(
        {"type": "system", "subtype": "init", "session_id": "replacement-sid"}
    )
    assert [r.get("method") for r in proc.requests] == ["initialize", "session/load"]
    assert native.active_thread_id == "verified-existing-sid"
    assert persisted == []

    try:
        await native.start()
        assert recovered_proc.requests[1]["params"]["sessionId"] == "verified-existing-sid"
        assert native.active_thread_id == "verified-existing-sid"
        assert persisted == []
    finally:
        await native.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "verified", "failure"),
    [
        ("initialize", False, "rpc"),
        ("initialize", True, "rpc"),
        ("session/load", True, "rpc"),
        ("initialize", True, "reset"),
        ("session/load", True, "reset"),
        ("session/load", True, "reset_after_pipe"),
        ("session/load", True, "pipe_without_eof"),
        ("session/load", True, "silent_exit"),
    ],
)
async def test_cursor_acp_retries_transient_startup_on_same_binding(
    monkeypatch: MonkeyPatch, phase: str, verified: bool, failure: str
) -> None:
    monkeypatch.setattr(
        "claude_hub.services.agent_stream.providers.cursor._migrate_legacy_cli_store_for_acp",
        lambda *args, **kwargs: None,
    )
    if failure == "pipe_without_eof":
        monkeypatch.setattr(
            "claude_hub.services.agent_stream.providers.cursor._ACP_EXIT_DIAGNOSTIC_TIMEOUT_S",
            0.02,
        )
    sess = _session(AgentType.CURSOR)
    if verified:
        sess.agent_session_id = "verified-existing-sid"
        sess.agent_session_id_verified = True
    persisted: List[str] = []
    native = CursorNativeSession(sess, conversation_id_persist=persisted.append)
    native._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]
    first = _InteractiveAcpProc(session_id="unused")
    first.stderr = _InteractiveAcpStream(eof=False)
    second = _InteractiveAcpProc(session_id="initial-sid")

    def reject_first(msg: Dict[str, Any]) -> None:
        if msg.get("method") != phase:
            first._on_stdin(msg)
            return
        first.requests.append(msg)
        if failure != "rpc":
            if failure == "pipe_without_eof":
                raise BrokenPipeError("stdin closed without stdout EOF")
            stderr = "" if failure == "silent_exit" else "socket connection failed: ECONNRESET"
            if failure == "reset_after_pipe":
                asyncio.get_running_loop().call_soon(first.crash, 1, stderr)
                raise BrokenPipeError("stdin closed before diagnostic")
            first.crash(exit_code=1, stderr_msg=stderr)
            return
        first.stdout.push_json(
            {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {
                    "code": -32603,
                    "message": "Internal error",
                    "data": {"message": "Failed to initialize session services"},
                },
            }
        )

    first.stdin._handler = reject_first
    spawn = AsyncMock(side_effect=[first, second])
    native._spawn_subprocess = spawn  # type: ignore[method-assign]
    try:
        await native.start()
        await native.start()
        assert spawn.await_count == 2
        assert first.returncode is not None
        requests = first.requests + second.requests
        assert not any(r["method"] == "session/new" for r in first.requests)
        assert sum(r["method"] == "session/new" for r in requests) == int(not verified)
        assert [r["params"]["sessionId"] for r in requests if r["method"] == "session/load"] == [
            "verified-existing-sid"
        ] * (2 if phase == "session/load" else int(verified))
        assert native.active_thread_id == ("verified-existing-sid" if verified else "initial-sid")
        assert persisted == ([] if verified else ["initial-sid"])
    finally:
        await native.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_order",
    [
        "exit_first",
        "pipe_first",
        "pipe_with_open_stdout",
        "timeout_with_open_stdout",
        "rpc_rejection_with_pipe",
    ],
)
async def test_cursor_acp_session_load_process_exit_does_not_fall_back_to_session_new(
    monkeypatch: MonkeyPatch, failure_order: str
) -> None:
    """When ``agent acp`` exits during ``session/load`` (e.g. ``Cannot use this
    model``) or times out, ``start()`` must fail closed instead of falling back
    to ``session/new`` on a dead/stalled server."""
    monkeypatch.setattr(
        "claude_hub.services.agent_stream.providers.cursor._migrate_legacy_cli_store_for_acp",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "claude_hub.services.agent_stream.providers.cursor._ACP_EXIT_DIAGNOSTIC_TIMEOUT_S",
        0.03,
    )
    monkeypatch.setattr(
        "claude_hub.services.agent_stream.providers.cursor._ACP_SESSION_INIT_TIMEOUT_S",
        0.03,
    )
    sess = _session(AgentType.CURSOR)
    sess.agent_session_id = "verified-existing-sid"
    sess.agent_session_id_verified = True
    persisted: List[str] = []
    native = CursorNativeSession(sess, conversation_id_persist=persisted.append)
    native._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]

    proc = _InteractiveAcpProc(session_id="should-never-be-created")
    proc.stderr = _InteractiveAcpStream(eof=False)
    orig_on_stdin = proc._on_stdin

    def crash_on_load(msg: Dict[str, Any]) -> None:
        if msg.get("method") == "session/load":
            proc.requests.append(msg)
            stderr = "Cannot use this model: gemini-example-model-1d11bad5f3fe-high"
            if failure_order == "rpc_rejection_with_pipe":
                proc.stdout.push_json(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {"code": -32602, "message": "Model rejected"},
                    }
                )
                raise BrokenPipeError("stdin closed with a correlated RPC rejection")
            if failure_order == "pipe_first":
                asyncio.get_running_loop().call_soon(proc.crash, 1, stderr)
                raise BrokenPipeError("stdin closed before diagnostic")
            if failure_order.endswith("_open_stdout"):
                proc.returncode = 1
                proc.stderr._queue.put_nowait(stderr.encode())
                proc.stderr.push_eof()
                # A descendant still owns stdout, so no EOF is published.
                if failure_order.startswith("pipe"):
                    raise BrokenPipeError("stdin closed while stdout remains open")
                return
            proc.crash(exit_code=1, stderr_msg=stderr)
            return
        orig_on_stdin(msg)

    proc.stdin._handler = crash_on_load
    spawn = AsyncMock(side_effect=[proc])
    native._spawn_subprocess = spawn  # type: ignore[method-assign]

    expected_error = (
        r"session/load was rejected \(RPC code -32602\)"
        if failure_order == "rpc_rejection_with_pipe"
        else "Cannot use this model: gemini-example-model-1d11bad5f3fe-high"
    )
    with pytest.raises(RuntimeError, match=expected_error):
        await native.start()

    assert spawn.await_count == 1
    assert [r.get("method") for r in proc.requests] == ["initialize", "session/load"]
    assert persisted == []
    assert native._conversation_id == "verified-existing-sid"

    # Timeout during session/load also fails closed without falling back to session/new.

    def stalled_process() -> _InteractiveAcpProc:
        process = _InteractiveAcpProc(session_id="should-never-be-created-on-timeout")

        def stall_on_load(msg: Dict[str, Any]) -> None:
            if msg.get("method") == "session/load":
                process.requests.append(msg)
                return
            process._on_stdin(msg)

        process.stdin._handler = stall_on_load
        return process

    stalled = [stalled_process(), stalled_process()]
    native._spawn_subprocess = AsyncMock(side_effect=stalled)  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="session/load: request timed out"):
        await native.start()

    for process in stalled:
        assert [r.get("method") for r in process.requests] == ["initialize", "session/load"]
        assert process.requests[1]["params"]["sessionId"] == "verified-existing-sid"
    assert persisted == []
    assert native._conversation_id == "verified-existing-sid"


def test_cursor_acp_task_tool_and_subagent_spawned_correlate_by_tool_call_id() -> None:
    adapter = CursorCliTranscriptAdapter()
    ctx = NormalizeContext(
        session_id="cursor-sess",
        tab_id="cursor-tab",
        agent_type=AgentType.CURSOR,
        run_epoch=1,
        turn_id="turn-acp-sub",
        main_thread_id="main-sid",
    )
    # 1. Task tool starts with _toolName="task" and omitted subagentType/agentId
    #    (as Cursor ACP extractToolCallInput emits for protobuf oneof subagentType).
    started = adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "main-sid",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call-task-1",
                    "kind": "other",
                    "title": "Task: Audit auth",
                    "status": "in_progress",
                    "rawInput": {
                        "_toolName": "task",
                        "description": "Audit auth",
                        "prompt": "Check auth middleware",
                    },
                },
            },
        },
        ctx,
    )
    assert len(started) == 1
    assert started[0].type == AgentStreamEventType.TOOL_CALL_STARTED
    assert started[0].payload["name"] == "Task"
    assert started[0].payload["args"]["subagentType"] == {"unspecified": {}}

    # 2. subagent_spawned arrives with _meta.cursor.toolCallId="call-task-1".
    spawned = adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "main-sid",
                "update": {
                    "sessionUpdate": "subagent_spawned",
                    "subagentSessionId": "child-sid.1",
                    "name": "explore",
                    "task": "Check auth middleware",
                    "_meta": {"cursor": {"toolCallId": "call-task-1", "agentId": "child-sid"}},
                },
            },
        },
        ctx,
    )
    assert len(spawned) == 1
    assert spawned[0].type == AgentStreamEventType.STATUS
    assert spawned[0].call_id == "call-task-1"
    assert spawned[0].payload["subagent_thread"] == "child-sid.1"
    assert spawned[0].payload["subagent_name"] == "explore"

    # 3. Task completion carries the enriched subagentType and receiverThreadIds.
    completed = adapter.normalize_line(
        {
            "method": "session/update",
            "params": {
                "sessionId": "main-sid",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "call-task-1",
                    "status": "completed",
                    "rawOutput": {"content": "Auth middleware verified."},
                },
            },
        },
        ctx,
    )
    assert len(completed) == 1
    assert completed[0].type == AgentStreamEventType.TOOL_CALL_COMPLETED
    assert completed[0].payload["args"]["subagentType"] == "explore"
    assert completed[0].payload["args"]["agentId"] == "child-sid"
    assert completed[0].payload["args"]["receiverThreadIds"] == ["child-sid.1"]


@pytest.mark.asyncio
async def test_codex_merges_live_subset_with_cache_and_refreshes_cache_only_models(
    tmp_path: Path,
) -> None:
    path = tmp_path / "models_cache.json"
    path.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": model,
                        "visibility": "list",
                        "display_name": "Cached " + model,
                        "default_reasoning_level": "ultra",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "ultra"}],
                    }
                    for model in [
                        "gpt-example-model-c886ad270fea",
                        "gpt-example-model-d050a243e4ed",
                        "cache-only",
                        "example-model-9a7e60cd1c7b",
                    ]
                ]
            }
        )
    )
    native = _codex_session()
    native.session.env = {"CODEX_HOME": str(tmp_path)}
    native.start = AsyncMock()  # type: ignore[method-assign]
    native._mode_discovery_attempted = True
    native._send_request = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "data": [
                {
                    "model": "gpt-example-model-c886ad270fea",
                    "displayName": "Live Sol",
                    "defaultReasoningEffort": "high",
                    "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
                },
                {"model": "example-model-9a7e60cd1c7b", "hidden": True},
            ]
        }
    )
    await native.prepare_capabilities()
    options = {m.id: m for m in native.capabilities().available_models}
    assert len(options) == len(native.capabilities().available_models)
    assert options["gpt-example-model-c886ad270fea"].label == "Live Sol"
    assert [
        e.id for e in options["gpt-example-model-c886ad270fea"].supported_reasoning_efforts
    ] == ["high"]
    assert options["gpt-example-model-d050a243e4ed"].default_reasoning_effort == "ultra"
    assert "example-model-9a7e60cd1c7b" not in options
    native.update_env(
        {
            "CODEX_HOME": str(tmp_path),
            "CODEX_MODEL": "gpt-example-model-d050a243e4ed",
            "CODEX_REASONING_EFFORT": "ultra",
        }
    )
    assert native._selected_reasoning_effort() == "ultra"
    payload = native._collaboration_mode_payload()
    assert payload is not None
    assert payload["settings"]["model"] == "gpt-example-model-d050a243e4ed"
    assert native._thread_config()["model"] == "gpt-example-model-d050a243e4ed"
    path.write_text('{"models": []}')
    await native.prepare_capabilities()
    assert "cache-only" not in {m.id for m in native.capabilities().available_models}
    assert "example-model-9a7e60cd1c7b" not in {
        m.id for m in native.capabilities().available_models
    }
    native._send_request.assert_awaited_once()
    assert native.capabilities().metadata_cacheable is False
    # Static fallback has no effort schema and must not discard an explicit override.
    assert native._selected_reasoning_effort() == "ultra"


@pytest.mark.asyncio
async def test_codex_failed_model_rpc_retains_cached_reasoning_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "CLAUDE_HUB_CODEX_FALLBACK_MODELS",
        "gpt-example-model-c886ad270fea,gpt-example-model-d050a243e4ed",
    )
    (tmp_path / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-example-model-c886ad270fea",
                        "visibility": "list",
                        "default_reasoning_level": "max",
                        "supported_reasoning_levels": [{"effort": "max"}],
                    }
                ]
            }
        )
    )
    native = _codex_session()
    native.session.env = {
        "CODEX_HOME": str(tmp_path),
        "CODEX_MODEL": "gpt-example-model-c886ad270fea",
    }
    native.start = AsyncMock()  # type: ignore[method-assign]
    native._mode_discovery_attempted = True
    native._send_request = AsyncMock(side_effect=RuntimeError("offline"))  # type: ignore[method-assign]
    await native.prepare_capabilities()
    options = {m.id: m for m in native.capabilities().available_models}
    assert options["gpt-example-model-c886ad270fea"].default_reasoning_effort == "max"
    assert native.current_reasoning_effort() == "max"
    assert "gpt-example-model-d050a243e4ed" in options
    assert native._provider_model_options is None


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["success", "rpc_error", "crash", "no_recovery"])
async def test_cursor_retriable_error_requires_recovery_and_success(ending: str) -> None:
    proc = _InteractiveAcpProc(session_id="recovery-test")
    native = CursorNativeSession(_session(AgentType.CURSOR))
    native._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]
    native._spawn_subprocess = AsyncMock(return_value=proc)  # type: ignore[method-assign]
    await native.start()
    try:
        await native.send_message("test", [])
        prompt = next(r for r in proc.requests if r.get("method") == "session/prompt")

        def update(update_kind: str, **fields: Any) -> None:
            proc.stdout.push_json(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "recovery-test",
                        "update": {"sessionUpdate": update_kind, **fields},
                    },
                }
            )

        update(
            "agent_message_chunk",
            content={
                "type": "text",
                "text": "\n\nError: RetriableError: [internal] HTTP/2 keepalive ping timed out after 5000ms",
            },
        )
        if ending == "success":
            update("agent_thought_chunk", content={"type": "text", "text": "resumed"})
            update("tool_call", toolCallId="call-1", title="tool", kind="other")
            update("agent_message_chunk", content={"type": "text", "text": "done"})
        if ending == "crash":
            await asyncio.sleep(0.02)
            proc.crash(stderr_msg="connection lost")
        elif ending == "rpc_error":
            proc.stdout.push_json(
                {
                    "jsonrpc": "2.0",
                    "id": prompt["id"],
                    "error": {"code": -32000, "message": "connection lost"},
                }
            )
        else:
            proc.stdout.push_json(
                {"jsonrpc": "2.0", "id": prompt["id"], "result": {"stopReason": "end_turn"}}
            )
        records = []
        while True:
            rec = await asyncio.wait_for(native.read_line(), 1)
            if rec is None:
                break
            records.append(rec)
            if rec.get("type") == "result":
                break
        result = next(r for r in records if r.get("type") == "result")
        assert result["is_error"] is (ending != "success")
        if ending != "success":
            assert "RetriableError" in result["error"]
        if ending == "rpc_error":
            assert "connection lost" in result["error"]
    finally:
        await native.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,action,restart",
    [
        ("ActionRequiredError", "login", True),
        ("RetriableError", "", True),
        ("ActionRequiredError", "upgrade", False),
    ],
)
async def test_cursor_runtime_diagnostics_and_next_send_recovery(
    kind: str, action: str, restart: bool, monkeypatch: MonkeyPatch
) -> None:
    cursor_module = importlib.import_module("claude_hub.services.agent_stream.providers.cursor")
    monkeypatch.setattr(cursor_module, "_migrate_legacy_cli_store_for_acp", lambda *args: None)
    procs = [_InteractiveAcpProc(session_id="same-conversation") for _ in range(2)]
    native = CursorNativeSession(_session(AgentType.CURSOR))
    native._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]
    native._spawn_subprocess = AsyncMock(side_effect=procs)  # type: ignore[method-assign]
    await native.start()
    try:
        await native.send_message("first user request", [])
        generation = native._stdout_generation

        async def notification(params: Dict[str, Any], gen: int = generation) -> None:
            await native._handle_notification(
                {"method": "_claude_hub/cursor_runtime", "params": params}, generation=gen
            )

        failed = {
            "sessionId": "same-conversation",
            "event": "error",
            "kind": kind,
            "action": action,
            "message": "upstream request rejected",
            "errorCode": 42,
            "headers": {"Authorization": "never persist"},
        }
        await notification({**failed, "sessionId": "child-session"})
        await notification(failed, generation - 1)
        assert not native._turn_error_emitted
        await native._handle_notification(
            {
                "method": "session/update",
                "params": {
                    "sessionId": "same-conversation",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "\n\nError: RetriableError: stalled"},
                    },
                },
            },
            generation=generation,
        )
        recovered = {"sessionId": "same-conversation", "event": "recovered"}
        await notification({**recovered, "sessionId": "child-session"})
        await notification(recovered, generation - 1)
        assert not native._transient_turn_recovered
        await notification(recovered)
        assert native._transient_turn_recovered
        await notification(
            {
                "sessionId": "same-conversation",
                "event": "connection",
                "state": "reconnecting",
                "attempt": 2,
            }
        )
        status = await asyncio.wait_for(native.read_line(), 1)
        assert status is not None and status["type"] == "acp_status"
        assert "attempt 2" in status["text"]
        assert not native._turn_error_emitted
        await notification(failed)
        error = await asyncio.wait_for(native.read_line(), 1)
        assert error is not None and error["type"] == "acp_error"
        assert "errorCode=42" in error["message"]
        assert "never persist" not in json.dumps(error)
        await notification(recovered)
        assert native._turn_error_emitted  # recovery never clears a terminal error
        # ACP's fallback message must not hide/duplicate the detailed error.
        await native._handle_notification(
            {
                "method": "session/update",
                "params": {
                    "sessionId": "same-conversation",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "\n\nPlease sign in to continue"},
                    },
                },
            },
            generation=generation,
        )
        prompt = next(r for r in procs[0].requests if r.get("method") == "session/prompt")
        procs[0].stdout.push_json(
            {"jsonrpc": "2.0", "id": prompt["id"], "result": {"stopReason": "end_turn"}}
        )
        result = await asyncio.wait_for(native.read_line(), 1)
        assert result is not None and result["type"] == "result" and result["is_error"]
        assert native._spawn_subprocess.await_count == 1
        assert len([r for r in procs[0].requests if r.get("method") == "session/prompt"]) == 1
        native.acknowledge_turn_complete()
        await notification(failed)  # no owning turn: do not reopen failed state
        await native.send_message("second explicit user request", [])
        assert native._spawn_subprocess.await_count == (2 if restart else 1)
        active = procs[1] if restart else procs[0]
        if restart:
            load = next(r for r in active.requests if r.get("method") == "session/load")
            assert load["params"]["sessionId"] == "same-conversation"
        prompts = [r for r in active.requests if r.get("method") == "session/prompt"]
        assert prompts[-1]["params"]["prompt"][-1]["text"].endswith("second explicit user request")
        assert not native._restart_before_send
        active.stdout.push_json(
            {"jsonrpc": "2.0", "id": prompts[-1]["id"], "result": {"stopReason": "end_turn"}}
        )
        result = await asyncio.wait_for(native.read_line(), 1)
        assert result is not None and result["type"] == "result" and not result["is_error"]
        native.acknowledge_turn_complete()
    finally:
        await native.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [1, 2])
async def test_cursor_load_timeout_retries_fresh_process_with_diagnostics(
    monkeypatch: MonkeyPatch, failures: int
) -> None:
    cursor_module = importlib.import_module("claude_hub.services.agent_stream.providers.cursor")
    monkeypatch.setattr(cursor_module, "_ACP_SESSION_INIT_TIMEOUT_S", 0.02)
    monkeypatch.setattr(cursor_module, "_ACP_STARTUP_RETRY_DELAY_S", 0.01)
    monkeypatch.setattr(cursor_module, "_is_empty_acp_shell", lambda *args: False)
    monkeypatch.setattr(cursor_module, "_migrate_legacy_cli_store_for_acp", lambda *args: None)
    sess = _session(AgentType.CURSOR)
    sess.agent_session_id = "verified-existing-sid"
    native = CursorNativeSession(sess)
    native._conversation_id_verified = True
    procs = [_InteractiveAcpProc(), _InteractiveAcpProc()]
    for proc in procs[:failures]:
        proc.stderr = _InteractiveAcpStream()
        original = proc._on_stdin

        def handler(msg: Dict[str, Any], proc: Any = proc, original: Any = original) -> None:
            if msg.get("method") == "session/load":
                proc.requests.append(msg)
                proc.stderr._queue.put_nowait(b"temporary upstream stall")
            else:
                original(msg)

        proc.stdin._handler = handler
    native._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]
    native._spawn_subprocess = AsyncMock(side_effect=procs)  # type: ignore[method-assign]
    try:
        if failures == 2:
            with pytest.raises(
                RuntimeError, match="session/load.*request timed out.*temporary upstream stall"
            ):
                await native.start()
        else:
            await native.start()
            assert native._acp_session_id == "verified-existing-sid"
        assert native._spawn_subprocess.await_count == 2
        assert procs[0].returncode is not None
    finally:
        await native.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ending",
    ["recovered", "recovered_silent", "failed", "connected_only", "no_followup", "cancelled"],
)
async def test_cursor_preload_background_completion_outcome(
    ending: str, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """Feed actual preload output through the provider, adapter and consumer.

    ACP catches the first run error, then drains background completions in
    finally. The installed SDK contract probe verifies this multi-run shape.
    """
    import os
    import shutil
    import subprocess

    from claude_hub.services.agent_stream.providers.cursor_helpers import _inject_acp_preload_env
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node required for the Cursor preload")
    script = r"""
    const ending = process.argv[2], records = [];
    const text = text => records.push({method:'session/update', params:{
      sessionId:'background-recovery', update:{sessionUpdate:'agent_message_chunk',
        content:{type:'text',text}},
    }});
    class Session {
      constructor() {
        this.sessionId='background-recovery'; this.agentStore={};
        this.connection={async extNotification(method,params) {records.push({method,params});}};
        this.sharedServices={agentClient:{async run(ctx,b,action,d,e,f,g,h,store,j,opts) {
          if (ending==='recovered_silent') {
            if (action==='followup') return;
            text('done');
          }
          if (action==='followup' && ending==='recovered') {text('done'); return;}
          if (ending==='connected_only') opts.onConnectionStateChange({state:'connected'});
          throw Object.assign(new Error(action+' transport exhausted'), {
            name:'RetriableError', kind:'RetriableError', requestId:action,
          });
        }}};
      }
      async processPrompt(request,token) {
        const run = action => this.sharedServices.agentClient.run(
          token,2,action,4,5,6,7,8,this.agentStore,10,{});
        try {await run('primary');}
        catch(error) {text('\n\nError: '+String(error));}
        finally {
          if (ending==='cancelled') token.canceled=true;
          else if (ending!=='no_followup') await run('followup');
        }
      }
    }
    globalThis.__claudeHubCursorAcpPreload.patchAgentSessionClass(Session);
    (async () => {
      const session=new Session(), token={canceled:false};
      let response;
      try {
        await session.processPrompt({},token);
        response={result:{stopReason:token.canceled?'cancelled':'end_turn'}};
      } catch(error) {response={error:{code:-32603,message:String(error)}};}
      console.log(JSON.stringify({records,response}));
    })().catch(error=>{console.error(error);process.exitCode=1});
    """
    result = subprocess.run(
        [node, "-e", script, "acp", ending],
        env=_inject_acp_preload_env(dict(os.environ)),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    emitted = json.loads(result.stdout)
    proc = _InteractiveAcpProc(session_id="background-recovery")
    native = CursorNativeSession(_session(AgentType.CURSOR))
    monkeypatch.setattr(native, "_build_provider_env", AsyncMock(return_value={"PATH": "/bin"}))
    monkeypatch.setattr(native, "_spawn_subprocess", AsyncMock(return_value=proc))
    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )
    tailer = SessionTailer(
        workspace_id="ws-background",
        session_id="sess-background",
        adapter=CursorCliTranscriptAdapter(),
        session_getter=lambda: native.session,
        store=AgentStreamStore("ws-background", "sess-background"),
        native_transport=native,
    )
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("test", [], client_turn_id="turn-background")
        prompt = next(r for r in proc.requests if r.get("method") == "session/prompt")
        for record in emitted["records"]:
            proc.stdout.push_json({"jsonrpc": "2.0", **record})
        proc.stdout.push_json({"jsonrpc": "2.0", "id": prompt["id"], **emitted["response"]})
        events = []
        while True:
            event = await asyncio.wait_for(queue.get(), 2)
            events.append(event)
            if event.type == AgentStreamEventType.TURN_COMPLETED:
                break
        failed = ending in {"failed", "connected_only", "no_followup"}
        expected = "failed" if failed else "cancelled" if ending == "cancelled" else "completed"
        assert events[-1].payload["status"] == expected
        errors = [e for e in events if e.type == AgentStreamEventType.ERROR]
        assert len(errors) == int(failed)
        if failed:
            action = "primary" if ending == "no_followup" else "followup"
            assert f"requestId={action}" in errors[0].payload["message"]
        if ending in {"recovered", "recovered_silent"}:
            assert events[-1].payload["assistant_text"] == "done"
        assert native._restart_before_send is failed
        assert not native.turn_in_flight
        assert len([r for r in proc.requests if r.get("method") == "session/prompt"]) == 1
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_cursor_retriable_recovery_completes_stream_turn(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    proc = _InteractiveAcpProc(session_id="recovery-stream")
    native = CursorNativeSession(_session(AgentType.CURSOR))
    monkeypatch.setattr(native, "_build_provider_env", AsyncMock(return_value={"PATH": "/bin"}))
    monkeypatch.setattr(native, "_spawn_subprocess", AsyncMock(return_value=proc))
    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )
    tailer = SessionTailer(
        workspace_id="ws-recovery",
        session_id="sess-recovery",
        adapter=CursorCliTranscriptAdapter(),
        session_getter=lambda: native.session,
        store=AgentStreamStore("ws-recovery", "sess-recovery"),
        native_transport=native,
    )
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("test", [], client_turn_id="turn-recovery")
        prompt = next(r for r in proc.requests if r.get("method") == "session/prompt")
        tailer._last_event_at = time.monotonic() - 100
        before_reconnect = tailer._last_event_at
        proc.stdout.push_json(
            {
                "jsonrpc": "2.0",
                "method": "_claude_hub/cursor_runtime",
                "params": {
                    "sessionId": "recovery-stream",
                    "event": "connection",
                    "state": "reconnecting",
                    "attempt": 2,
                },
            }
        )
        while True:
            reconnect = await asyncio.wait_for(queue.get(), 1)
            assert reconnect.type != AgentStreamEventType.TURN_COMPLETED
            if reconnect.type == AgentStreamEventType.STATUS:
                assert "reconnecting" in reconnect.payload["text"]
                break
        assert tailer._last_event_at > before_reconnect
        assert native.turn_in_flight
        for kind, text in (
            (
                "agent_message_chunk",
                "\n\nError: RetriableError: [internal] HTTP/2 keepalive ping timed out after 5000ms",
            ),
            ("agent_thought_chunk", "resumed"),
            ("agent_message_chunk", "done"),
        ):
            proc.stdout.push_json(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "recovery-stream",
                        "update": {
                            "sessionUpdate": kind,
                            "content": {"type": "text", "text": text},
                        },
                    },
                }
            )
        proc.stdout.push_json(
            {"jsonrpc": "2.0", "id": prompt["id"], "result": {"stopReason": "end_turn"}}
        )
        events = []
        while True:
            event = await asyncio.wait_for(queue.get(), timeout=2)
            events.append(event)
            if event.type == AgentStreamEventType.TURN_COMPLETED:
                break
        assert events[-1].payload["status"] == "completed"
        assert events[-1].payload["assistant_text"] == "done"
        assert not any(e.type == AgentStreamEventType.ERROR for e in events)
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_codex_slow_model_list_returns_disk_catalog_within_budget_and_shares_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import claude_hub.services.agent_stream.providers.codex as codex_provider

    monkeypatch.setattr(codex_provider, "_DISCOVERED_CATALOG_CACHE", {})
    monkeypatch.setattr(codex_provider, "_FOREGROUND_MODEL_DISCOVERY_BUDGET_S", 0.03)
    (tmp_path / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "cached-fast-model",
                        "display_name": "Cached Fast Model",
                        "visibility": "list",
                        "default_reasoning_level": "high",
                        "supported_reasoning_levels": [{"effort": "high"}],
                    }
                ]
            }
        )
    )

    class _RealSubprocessMarker(asyncio.subprocess.Process):
        def __init__(self) -> None:
            pass

    release_rpc = asyncio.Event()
    rpc_calls = 0

    async def slow_send_request(
        self: CodexNativeSession, method: str, params: Dict[str, Any]
    ) -> Any:
        nonlocal rpc_calls
        if method == "model/list":
            rpc_calls += 1
            await release_rpc.wait()
            return {
                "data": [
                    {
                        "model": "live-discovered-model",
                        "displayName": "Live Discovered Model",
                        "defaultReasoningEffort": "medium",
                        "supportedReasoningEfforts": [{"reasoningEffort": "medium"}],
                    }
                ]
            }
        return {"data": []}

    monkeypatch.setattr(CodexNativeSession, "_send_request", slow_send_request)

    first = _codex_session()
    first.session.env = {"CODEX_HOME": str(tmp_path)}
    first.start = AsyncMock()  # type: ignore[method-assign]
    first._process = _RealSubprocessMarker()
    first._mode_discovery_attempted = True

    try:
        await asyncio.wait_for(first.prepare_capabilities(), timeout=0.5)
        initial_ids = [m.id for m in first.capabilities().available_models]
        assert "cached-fast-model" in initial_ids
        assert "live-discovered-model" not in initial_ids

        release_rpc.set()
        assert first._model_discovery_task is not None
        await asyncio.wait_for(first._model_discovery_task, timeout=1.0)
        merged_ids = [m.id for m in first.capabilities().available_models]
        assert merged_ids[0] == "live-discovered-model"
        assert "cached-fast-model" in merged_ids

        # A second Codex session in the same scope reuses the discovered catalog
        # immediately without issuing another slow model/list RPC.
        second = _codex_session()
        second.session.env = {"CODEX_HOME": str(tmp_path)}
        second.start = AsyncMock()  # type: ignore[method-assign]
        second._process = _RealSubprocessMarker()
        second._mode_discovery_attempted = True
        await second.prepare_capabilities()
        assert [m.id for m in second.capabilities().available_models][0] == "live-discovered-model"
        assert rpc_calls == 1
    finally:
        release_rpc.set()
        if first._model_discovery_task is not None and not first._model_discovery_task.done():
            await first._model_discovery_task


@pytest.mark.asyncio
async def test_claude_persistent_stream_json_reuses_stdin_across_turns(
    monkeypatch: MonkeyPatch,
) -> None:
    """Claude persistent stream-json keeps stdin open and reuses the warm process
    across consecutive turns without respawning."""
    native = ClaudeNativeSession(_session(AgentType.CLAUDE))
    monkeypatch.setattr(native, "_build_provider_env", AsyncMock(return_value={"PATH": "/bin"}))
    proc = _FakeProcess(stdout_lines=[])
    spawn_mock = AsyncMock(return_value=proc)

    with patch("asyncio.create_subprocess_exec", spawn_mock):
        try:
            await native.send_message("first turn", [])
            assert spawn_mock.await_count == 1
            assert proc.stdin._closed is False

            init_record = {"type": "system", "subtype": "init", "session_id": "conv-persisted-1"}
            proc.stdout.push(json.dumps(init_record).encode() + b"\n")
            read_init = await asyncio.wait_for(native.read_line(), timeout=1.0)
            assert read_init == init_record
            native.maybe_capture_conversation_id(read_init)
            assert native._conversation_id == "conv-persisted-1"
            assert native._conversation_id_verified is True

            first_uuid = native._input_message_uuid
            assert first_uuid is not None
            result_1 = {"type": "result", "subtype": "success", "user_message_uuid": first_uuid}
            proc.stdout.push(json.dumps(result_1).encode() + b"\n")
            read_res1 = await asyncio.wait_for(native.read_line(), timeout=1.0)
            assert read_res1 == result_1
            assert native.accepts_notification(read_res1) is True
            native.acknowledge_turn_complete()
            assert native.turn_in_flight is False
            assert native._process is proc

            # Second turn must write to the same process's stdin without spawning a new process.
            await native.send_message("second turn", [])
            assert spawn_mock.await_count == 1
            assert native.turn_in_flight is True
            second_uuid = native._input_message_uuid
            assert second_uuid is not None and second_uuid != first_uuid
            assert len(proc.stdin.written) == 2
            second_envelope = json.loads(proc.stdin.written[1].decode("utf-8"))
            assert second_envelope["uuid"] == second_uuid
            assert second_envelope["message"]["content"][-1]["text"] == "second turn"
        finally:
            await native.stop()


@pytest.mark.asyncio
async def test_claude_idle_process_reap_and_seamless_resume_on_next_turn(
    monkeypatch: MonkeyPatch,
) -> None:
    """When idle past idle_process_ttl_s, ClaudeSession releases the subprocess
    and seamlessly respawns with ``--resume <conversation_id>`` on the next turn."""
    native = ClaudeNativeSession(_session(AgentType.CLAUDE))
    native.idle_process_ttl_s = 0.02
    monkeypatch.setattr(native, "_build_provider_env", AsyncMock(return_value={"PATH": "/bin"}))
    proc_1 = _FakeProcess(stdout_lines=[])
    proc_2 = _FakeProcess(stdout_lines=[])
    spawn_calls: list[tuple[Any, ...]] = []

    async def fake_exec(*args: Any, **kwargs: Any) -> _FakeProcess:
        spawn_calls.append(args)
        return proc_1 if len(spawn_calls) == 1 else proc_2

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        try:
            await native.send_message("turn 1", [])
            init_rec = {"type": "system", "subtype": "init", "session_id": "conv-idle-resume"}
            proc_1.stdout.push(json.dumps(init_rec).encode() + b"\n")
            rec = await asyncio.wait_for(native.read_line(), timeout=1.0)
            assert rec is not None
            native.maybe_capture_conversation_id(rec)
            native.acknowledge_turn_complete()
            assert native._process is proc_1

            # Wait for tiered idle reaper to release proc_1.
            await asyncio.sleep(0.06)
            assert native._process is None
            assert proc_1._terminated is True
            assert native._conversation_id == "conv-idle-resume"
            assert native._conversation_id_verified is True

            # Next turn seamlessly respawns with --resume conv-idle-resume.
            await native.send_message("turn 2 after idle reap", [])
            assert len(spawn_calls) == 2
            second_cmd = list(spawn_calls[1])
            resume_idx = second_cmd.index("--resume")
            assert second_cmd[resume_idx + 1] == "conv-idle-resume"
            assert native._process is proc_2
        finally:
            await native.stop()


@pytest.mark.asyncio
async def test_claude_unexpected_eof_rebuilds_with_resume_and_uuid_isolation(
    monkeypatch: MonkeyPatch,
) -> None:
    """If the persistent Claude process hits unexpected EOF between turns, the
    next turn transparently rebuilds with ``--resume`` and isolates completion
    by ``user_message_uuid``."""
    native = ClaudeNativeSession(_session(AgentType.CLAUDE))
    monkeypatch.setattr(native, "_build_provider_env", AsyncMock(return_value={"PATH": "/bin"}))
    proc_1 = _FakeProcess(stdout_lines=[])
    proc_2 = _FakeProcess(stdout_lines=[])
    spawn_calls: list[tuple[Any, ...]] = []

    async def fake_exec(*args: Any, **kwargs: Any) -> _FakeProcess:
        spawn_calls.append(args)
        return proc_1 if len(spawn_calls) == 1 else proc_2

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        try:
            await native.send_message("turn 1", [])
            init_rec = {"type": "system", "subtype": "init", "session_id": "conv-eof-resume"}
            proc_1.stdout.push(json.dumps(init_rec).encode() + b"\n")
            rec = await asyncio.wait_for(native.read_line(), timeout=1.0)
            assert rec is not None
            native.maybe_capture_conversation_id(rec)
            u1 = native._input_message_uuid
            proc_1.stdout.push(
                json.dumps(
                    {"type": "result", "subtype": "success", "user_message_uuid": u1}
                ).encode()
                + b"\n"
            )
            res = await asyncio.wait_for(native.read_line(), timeout=1.0)
            assert res is not None and native.accepts_notification(res)
            native.acknowledge_turn_complete()

            # Simulate unexpected process exit (EOF on proc_1 stdout).
            proc_1.stdout.push(b"")
            eof = await asyncio.wait_for(native.read_line(), timeout=1.0)
            assert eof is None
            assert native._persistent_eof_seen is True

            # Next turn automatically spawns proc_2 with --resume conv-eof-resume.
            await native.send_message("turn 2 after eof", [])
            assert len(spawn_calls) == 2
            second_cmd = list(spawn_calls[1])
            resume_idx = second_cmd.index("--resume")
            assert second_cmd[resume_idx + 1] == "conv-eof-resume"
            u2 = native._input_message_uuid
            assert u2 is not None and u2 != u1

            # Stale result from u1 must be rejected; u2's result is accepted.
            assert (
                native.accepts_notification(
                    {"type": "result", "subtype": "success", "user_message_uuid": u1}
                )
                is False
            )
            assert (
                native.accepts_notification(
                    {"type": "result", "subtype": "success", "user_message_uuid": u2}
                )
                is True
            )
        finally:
            await native.stop()


@pytest.mark.asyncio
async def test_claude_in_turn_active_steering_appends_stdin_and_updates_uuid(
    monkeypatch: MonkeyPatch,
) -> None:
    """Steering an active Claude turn writes a new SDKUserMessage to the live
    stdin without killing the process and updates user_message_uuid filtering."""
    native = ClaudeNativeSession(_session(AgentType.CLAUDE))
    monkeypatch.setattr(native, "_build_provider_env", AsyncMock(return_value={"PATH": "/bin"}))
    proc = _FakeProcess(stdout_lines=[])

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        try:
            await native.send_message("initial instruction", [])
            init_rec = {"type": "system", "subtype": "init", "session_id": "conv-steer"}
            proc.stdout.push(json.dumps(init_rec).encode() + b"\n")
            rec = await asyncio.wait_for(native.read_line(), timeout=1.0)
            assert rec is not None
            native.maybe_capture_conversation_id(rec)

            first_uuid = native._input_message_uuid
            assert first_uuid is not None

            steered = await native.steer_active_turn("steered adjustment", [_VALID_PNG])
            assert steered is True
            assert proc._terminated is False
            assert native.turn_in_flight is True
            steered_uuid = native._input_message_uuid
            assert steered_uuid is not None and steered_uuid != first_uuid
            assert len(proc.stdin.written) == 2
            steered_envelope = json.loads(proc.stdin.written[1].decode("utf-8"))
            assert steered_envelope["uuid"] == steered_uuid
            assert steered_envelope["message"]["content"][0]["type"] == "image"
            assert steered_envelope["message"]["content"][1]["text"] == "steered adjustment"

            # Pre-steer result record is ignored; steered result record is accepted.
            assert (
                native.accepts_notification(
                    {"type": "result", "subtype": "success", "user_message_uuid": first_uuid}
                )
                is False
            )
            assert (
                native.accepts_notification(
                    {"type": "result", "subtype": "success", "user_message_uuid": steered_uuid}
                )
                is True
            )
        finally:
            await native.stop()


@pytest.mark.asyncio
async def test_codex_steer_active_turn_uses_turn_steer_and_falls_back_on_error() -> None:
    """CodexProtocolSession.steer_active_turn sends ``turn/steer`` with
    expectedTurnId and returns False on RPC error so the caller can fall back
    to turn/interrupt."""
    native = _codex_session()
    native._started = True
    native._process = cast(asyncio.subprocess.Process, _FakeProcess([]))
    native._thread_id = "th-steer-1"
    native._provider_turn_id = "tu-active-1"
    native._turn_in_flight = True
    native._hub_runtime_guidance_injected = True

    calls: list[tuple[str, Dict[str, Any]]] = []

    async def fake_send_request(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        calls.append((method, params))
        return {"turnId": "tu-steered-2"}

    native._send_request = fake_send_request  # type: ignore[method-assign]
    steered = await native.steer_active_turn("focus on unit tests", [_VALID_PNG])
    assert steered is True
    assert len(calls) == 1
    method, params = calls[0]
    assert method == "turn/steer"
    assert params["threadId"] == "th-steer-1"
    assert params["expectedTurnId"] == "tu-active-1"
    assert params["input"][0] == {"type": "text", "text": "focus on unit tests"}
    assert params["input"][1]["type"] == "localImage"
    assert native._provider_turn_id == "tu-steered-2"
    assert len(native._inflight_images) == 1
    native._cleanup_images(native._inflight_images)
    native._inflight_images = []

    from claude_hub.services.agent_stream.providers.contracts import ProviderRpcError

    # When turn/steer raises ProviderRpcError (e.g. method not found or no active turn),
    # steer_active_turn cleans up staged images and returns False without clobbering last_error.
    async def failing_send_request(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        raise ProviderRpcError("turn/steer unsupported", code=-32601)

    native._send_request = failing_send_request  # type: ignore[method-assign]
    native._last_error = None
    steered_fail = await native.steer_active_turn("fallback message", [_VALID_PNG])
    assert steered_fail is False
    assert native._last_error is None
    assert native._inflight_images == []

    # When turn/steer was already written to the pipe and awaiting its ACK times
    # out, steer_active_turn must NOT return False (which would trigger
    # turn/interrupt + turn/start duplicate submission). Instead it retains
    # in-flight image ownership, marks submission delivery uncertain, and raises.
    orig_send_req = CodexNativeSession._send_request
    native._send_request = orig_send_req.__get__(native, CodexNativeSession)  # type: ignore[method-assign]
    monkeypatch_runtime = native._runtime
    orig_grace = monkeypatch_runtime.startup_grace_s
    object.__setattr__(monkeypatch_runtime, "startup_grace_s", lambda: 0.02)
    try:
        with pytest.raises(RuntimeError, match="codex turn/steer timed out"):
            await native.steer_active_turn("written but ack timed out", [_VALID_PNG])
        assert native._delivery_uncertain is True
        assert native._submission_delivery_uncertain is True
        assert native._native_stop_requires_confirmation is True
        assert native._last_error is None
        assert len(native._inflight_images) == 1
        assert native._inflight_images[0].exists()
    finally:
        object.__setattr__(monkeypatch_runtime, "startup_grace_s", orig_grace)
        native._cleanup_images(native._inflight_images)
        native._inflight_images = []


@pytest.mark.asyncio
async def test_tailer_send_message_steer_uses_native_active_steering_and_falls_back(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """SessionTailer.send_message(delivery='steer') uses native active steering
    when supported, and falls back to cancel_active_turn + send_message when
    steer_active_turn returns False."""
    from claude_hub.services.agent_stream.providers.contracts import ProviderRpcError
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )
    native = _codex_session()
    native._started = True
    native._process = cast(asyncio.subprocess.Process, _FakeProcess([]))
    native._thread_id = "th-tailer-steer"
    rpc_calls: list[tuple[str, Dict[str, Any]]] = []
    steer_should_succeed = True

    async def fake_rpc(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        rpc_calls.append((method, params))
        if method == "turn/start":
            return {"turn": {"id": f"tu-{len(rpc_calls)}", "status": "running"}}
        if method == "turn/steer":
            if not steer_should_succeed:
                raise ProviderRpcError("cannot steer", code=-32000)
            return {"turnId": "tu-steered"}
        if method == "turn/interrupt":
            native._notification_queue.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {
                        "threadId": "th-tailer-steer",
                        "turn": {"id": params.get("turnId"), "status": "interrupted"},
                    },
                }
            )
            return {}
        return {}

    native._send_request = fake_rpc  # type: ignore[method-assign]
    store = AgentStreamStore("ws-steer", "sess-steer")
    tailer = SessionTailer(
        workspace_id="ws-steer",
        session_id="sess-steer",
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: native.session,
        store=store,
        native_transport=native,
    )
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("turn 1", [], client_turn_id="c-turn-1")
        ev1 = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert ev1.type == AgentStreamEventType.TURN_STARTED
        assert ev1.turn_id == "c-turn-1"
        assert [m for m, _ in rpc_calls] == ["turn/start"]

        # Steer in-turn: succeeds via turn/steer without turn/interrupt.
        await tailer.send_message("steer 1", [], client_turn_id="c-turn-2", delivery="steer")
        ev_cancel = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert ev_cancel.type == AgentStreamEventType.TURN_COMPLETED
        assert ev_cancel.turn_id == "c-turn-1"
        assert ev_cancel.payload["status"] == "cancelled"
        ev2 = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert ev2.type == AgentStreamEventType.TURN_STARTED
        assert ev2.turn_id == "c-turn-2"
        assert [m for m, _ in rpc_calls] == ["turn/start", "turn/steer"]
        assert tailer._active_turn_id == "c-turn-2"
        assert native.turn_in_flight is True

        # Steer when turn/steer fails: smoothly falls back to turn/interrupt + turn/start.
        steer_should_succeed = False
        await tailer.send_message(
            "steer 2 fallback", [], client_turn_id="c-turn-3", delivery="steer"
        )
        assert [m for m, _ in rpc_calls] == [
            "turn/start",
            "turn/steer",
            "turn/steer",
            "turn/interrupt",
            "turn/start",
        ]
        assert tailer._active_turn_id == "c-turn-3"
        assert native.turn_in_flight is True
        ev_cancel_2 = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert ev_cancel_2.type == AgentStreamEventType.TURN_COMPLETED
        assert ev_cancel_2.turn_id == "c-turn-2"
        ev3 = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert ev3.type == AgentStreamEventType.TURN_STARTED
        assert ev3.turn_id == "c-turn-3"

        # When turn/steer has already been written to the pipe and its ACK times
        # out, send_message(delivery="steer") must surface the timeout under
        # submission delivery uncertainty and NEVER call turn/interrupt + turn/start
        # to auto-replay the same input.
        async def timeout_after_write_rpc(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
            rpc_calls.append((method, params))
            if method == "turn/steer":
                native._last_request_written = True
                raise RuntimeError("codex turn/steer timed out")
            if method == "turn/interrupt":
                native._notification_queue.put_nowait(
                    {
                        "jsonrpc": "2.0",
                        "method": "turn/completed",
                        "params": {
                            "threadId": "th-tailer-steer",
                            "turn": {"id": params.get("turnId"), "status": "interrupted"},
                        },
                    }
                )
            return {}

        native._send_request = timeout_after_write_rpc  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="codex turn/steer timed out"):
            await tailer.send_message(
                "steer 3 uncertain timeout", [], client_turn_id="c-turn-4", delivery="steer"
            )
        # Only a single turn/steer was issued; NO turn/interrupt or duplicate turn/start!
        assert [m for m, _ in rpc_calls] == [
            "turn/start",
            "turn/steer",
            "turn/steer",
            "turn/interrupt",
            "turn/start",
            "turn/steer",
        ]
        assert native._delivery_uncertain is True
        assert native.turn_in_flight is True
        assert tailer._active_turn_id == "c-turn-4"
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_tailer_native_steering_migrates_mid_stream_text_and_tool_state(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """Native in-turn steering migrates the adapter's _TurnAccumulator to the
    steered turn's run_epoch so mid-message text deltas + final snapshots and
    in-flight tool calls do not duplicate prefixes or re-emit tool cards."""
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )
    native = ClaudeNativeSession(_session(AgentType.CLAUDE))
    monkeypatch.setattr(native, "_build_provider_env", AsyncMock(return_value={"PATH": "/bin"}))
    proc = _FakeProcess(stdout_lines=[])

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        store = AgentStreamStore("ws-steer-mid", "sess-steer-mid")
        tailer = SessionTailer(
            workspace_id="ws-steer-mid",
            session_id="sess-steer-mid",
            adapter=ClaudeJsonlAdapter(),
            session_getter=lambda: native.session,
            store=store,
            native_transport=native,
        )
        queue = await tailer.subscribe()
        completion_q = await tailer.subscribe_completion()
        try:
            await tailer.send_message("start work", [], client_turn_id="turn-1")
            ev_start_1 = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_start_1.type == AgentStreamEventType.TURN_STARTED
            assert ev_start_1.turn_id == "turn-1"

            # Provider initializes, opens an assistant message, streams "Hello"
            # and starts a tool_use block before the user steers in-place.
            pre_steer_records: list[Dict[str, Any]] = [
                {"type": "system", "subtype": "init", "session_id": "conv-mid-steer"},
                {
                    "type": "stream_event",
                    "event": {"type": "message_start", "message": {"id": "msg-shared-1"}},
                },
                {
                    "type": "stream_event",
                    "event": {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": "Hello"},
                    },
                },
                {
                    "type": "stream_event",
                    "event": {
                        "type": "content_block_start",
                        "index": 1,
                        "content_block": {
                            "type": "tool_use",
                            "id": "tool-keep-1",
                            "name": "Bash",
                            "input": {},
                        },
                    },
                },
                {
                    "type": "stream_event",
                    "event": {
                        "type": "content_block_delta",
                        "index": 1,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": '{"command": "pytest"}',
                        },
                    },
                },
                {
                    "type": "stream_event",
                    "event": {"type": "content_block_stop", "index": 1},
                },
            ]
            for rec in pre_steer_records:
                proc.stdout.push(json.dumps(rec).encode() + b"\n")

            delta_1 = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert delta_1.type == AgentStreamEventType.TEXT_DELTA
            assert delta_1.payload["text"] == "Hello"
            tool_start = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert tool_start.type == AgentStreamEventType.TOOL_CALL_STARTED
            assert tool_start.call_id == "tool-keep-1"
            assert "tool-keep-1" in tailer._active_tool_call_ids

            # User steers in-place while msg-shared-1 and tool-keep-1 are active.
            await tailer.send_message(
                "add world and finish", [], client_turn_id="turn-2", delivery="steer"
            )
            ev_cancel_1 = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_cancel_1.type == AgentStreamEventType.TURN_COMPLETED
            assert ev_cancel_1.turn_id == "turn-1"
            assert ev_cancel_1.payload["status"] == "cancelled"
            ev_start_2 = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_start_2.type == AgentStreamEventType.TURN_STARTED
            assert ev_start_2.turn_id == "turn-2"
            # In-flight tool call remains tracked across native in-turn steering.
            assert "tool-keep-1" in tailer._active_tool_call_ids

            # Provider continues the same message with " world" and then emits
            # the authoritative assistant snapshot containing full "Hello world"
            # and the same tool_use block, followed by tool_result and result.
            steered_uuid = native._input_message_uuid
            post_steer_records: list[Dict[str, Any]] = [
                {
                    "type": "stream_event",
                    "event": {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": " world"},
                    },
                },
                {
                    "type": "stream_event",
                    "event": {"type": "message_stop"},
                },
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg-shared-1",
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "Hello world"},
                            {
                                "type": "tool_use",
                                "id": "tool-keep-1",
                                "name": "Bash",
                                "input": {"command": "pytest"},
                            },
                        ],
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tool-keep-1",
                                "content": "1 passed",
                            }
                        ],
                    },
                },
                {
                    "type": "result",
                    "subtype": "success",
                    "user_message_uuid": steered_uuid,
                },
            ]
            for rec in post_steer_records:
                proc.stdout.push(json.dumps(rec).encode() + b"\n")

            delta_2 = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert delta_2.type == AgentStreamEventType.TEXT_DELTA
            assert delta_2.payload["text"] == " world"
            assert delta_2.turn_id == "turn-2"

            # The assistant snapshot must NOT re-emit "Hello world" or a duplicate
            # TOOL_CALL_STARTED for tool-keep-1; the next event is TOOL_CALL_COMPLETED.
            tool_done = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert tool_done.type == AgentStreamEventType.TOOL_CALL_COMPLETED
            assert tool_done.call_id == "tool-keep-1"
            # Persistent tool event attribution is preserved on the turn/epoch
            # that started the tool call so turn-scoped reducers merge start
            # and completion into one record.
            assert tool_done.turn_id == "turn-1"
            assert tool_done.run_epoch == tool_start.run_epoch
            assert "tool-keep-1" not in tailer._active_tool_call_ids

            done_2 = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert done_2.type == AgentStreamEventType.TURN_COMPLETED
            assert done_2.turn_id == "turn-2"
            assert done_2.payload["status"] == "completed"
            assert done_2.payload["assistant_text"] == " world"

            # Replay the persisted store through a turn-scoped tool reducer:
            # tool-keep-1 must resolve to a single complete record with name,
            # args, result, and completed status (never split into a result-less
            # card on turn-1 and a name/args-less card on turn-2).
            persisted_page = await store.read_since(0, 100, compact=False)
            tool_records_by_turn: Dict[tuple[Optional[str], str], Dict[str, Any]] = {}
            for ev in persisted_page.events:
                if ev.type == AgentStreamEventType.TOOL_CALL_STARTED and ev.call_id:
                    key = (ev.turn_id, ev.call_id)
                    rec = tool_records_by_turn.setdefault(key, {})
                    rec["name"] = ev.payload.get("name")
                    rec["args"] = ev.payload.get("args")
                    rec["status"] = "running"
                elif ev.type == AgentStreamEventType.TOOL_CALL_COMPLETED and ev.call_id:
                    key = (ev.turn_id, ev.call_id)
                    rec = tool_records_by_turn.setdefault(key, {})
                    rec["status"] = ev.payload.get("status")
                    rec["result"] = ev.payload.get("result")
            assert list(tool_records_by_turn.keys()) == [("turn-1", "tool-keep-1")]
            merged_tool = tool_records_by_turn[("turn-1", "tool-keep-1")]
            assert merged_tool == {
                "name": "Bash",
                "args": {"command": "pytest"},
                "status": "completed",
                "result": "1 passed",
            }
        finally:
            await tailer.stop()


@pytest.mark.asyncio
async def test_claude_active_turn_eof_auto_recovers_once_and_respects_delivery_uncertainty(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """When a persistent Claude process hits unexpected EOF during an active turn
    before emitting output or result, it automatically respawns once with
    ``--resume`` and the same ``user_message_uuid``. If output/tool activity had
    already streamed before EOF, it marks ``_delivery_uncertain`` and does not
    auto-replay."""
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )
    sess = _session(AgentType.CLAUDE).model_copy(
        update={
            "agent_session_id": "conv-active-eof",
            "agent_session_id_verified": True,
        }
    )
    native = ClaudeNativeSession(sess)
    monkeypatch.setattr(native, "_build_provider_env", AsyncMock(return_value={"PATH": "/bin"}))
    proc_1 = _FakeProcess(stdout_lines=[])
    proc_2 = _FakeProcess(stdout_lines=[])
    proc_3 = _FakeProcess(stdout_lines=[])
    procs = [proc_1, proc_2, proc_3]
    spawn_cmds: list[list[str]] = []

    async def fake_exec(*args: Any, **kwargs: Any) -> _FakeProcess:
        idx = len(spawn_cmds)
        spawn_cmds.append(list(args))
        return procs[idx]

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        store = AgentStreamStore("ws-eof-rec", "sess-eof-rec")
        tailer = SessionTailer(
            workspace_id="ws-eof-rec",
            session_id="sess-eof-rec",
            adapter=ClaudeJsonlAdapter(),
            session_getter=lambda: sess,
            store=store,
            native_transport=native,
        )
        queue = await tailer.subscribe()
        try:
            await tailer.send_message("recover me seamlessly", [], client_turn_id="turn-eof-1")
            ev_start = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_start.type == AgentStreamEventType.TURN_STARTED
            assert len(spawn_cmds) == 1
            original_uuid = native._input_message_uuid
            assert original_uuid is not None

            # proc_1 emits init then hits unexpected EOF before any assistant output or result.
            proc_1.stdout.push(
                json.dumps(
                    {"type": "system", "subtype": "init", "session_id": "conv-active-eof"}
                ).encode()
                + b"\n"
            )
            proc_1.stdout.push(b"")

            # Wait for bounded auto-recovery to spawn proc_2 with --resume and same uuid.
            for _ in range(50):
                if len(spawn_cmds) >= 2:
                    break
                await asyncio.sleep(0.01)
            assert len(spawn_cmds) == 2
            assert "--resume" in spawn_cmds[1]
            assert spawn_cmds[1][spawn_cmds[1].index("--resume") + 1] == "conv-active-eof"
            assert native._input_message_uuid == original_uuid
            replayed_envelope = json.loads(proc_2.stdin.written[0].decode("utf-8"))
            assert replayed_envelope["uuid"] == original_uuid

            # proc_2 completes the turn using the same user_message_uuid.
            for rec in (
                {"type": "system", "subtype": "init", "session_id": "conv-active-eof"},
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg-rec-1",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Recovered answer"}],
                    },
                },
                {
                    "type": "result",
                    "subtype": "success",
                    "user_message_uuid": original_uuid,
                },
            ):
                proc_2.stdout.push(json.dumps(rec).encode() + b"\n")

            ev_delta = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_delta.type == AgentStreamEventType.TEXT_DELTA
            assert ev_delta.payload["text"] == "Recovered answer"
            ev_done = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_done.type == AgentStreamEventType.TURN_COMPLETED
            assert ev_done.payload["status"] == "completed"
            assert ev_done.turn_id == "turn-eof-1"

            # Turn 2: if assistant/tool output already streamed before unexpected EOF,
            # delivery is uncertain so it must NOT auto-replay a second time.
            await tailer.send_message("turn with side effect", [], client_turn_id="turn-eof-2")
            ev_start_2 = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_start_2.type == AgentStreamEventType.TURN_STARTED
            proc_2.stdout.push(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "id": "msg-side-effect",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "tool-1",
                                    "name": "Bash",
                                    "input": {"command": "rm -f tmp"},
                                }
                            ],
                        },
                    }
                ).encode()
                + b"\n"
            )
            ev_tool = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_tool.type == AgentStreamEventType.TOOL_CALL_STARTED
            proc_2.stdout.push(b"")

            ev_err = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_err.type == AgentStreamEventType.ERROR
            ev_fail = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_fail.type == AgentStreamEventType.TURN_COMPLETED
            assert ev_fail.payload["status"] == "failed"
            assert len(spawn_cmds) == 2
            assert native._delivery_uncertain is True

            # Turn 3: if active-turn EOF recovery fails when spawning the
            # replacement process (after _stdout_generation has already advanced),
            # read_line() must still receive the terminal EOF sentinel on the
            # current generation so the turn fails promptly with a single
            # TURN_COMPLETED(status="failed") instead of hanging with
            # turn_in_flight=True.
            async def fail_on_replacement_spawn(*args: Any, **kwargs: Any) -> _FakeProcess:
                spawn_cmds.append(list(args))
                if len(spawn_cmds) == 3:
                    return proc_3
                raise OSError("replacement claude binary spawn failed")

            with patch("asyncio.create_subprocess_exec", side_effect=fail_on_replacement_spawn):
                await tailer.send_message("turn spawn fail on eof", [], client_turn_id="turn-eof-3")
                ev_start_3 = await asyncio.wait_for(queue.get(), timeout=1.0)
                assert ev_start_3.type == AgentStreamEventType.TURN_STARTED
                proc_3.stdout.push(
                    json.dumps(
                        {"type": "system", "subtype": "init", "session_id": "conv-active-eof"}
                    ).encode()
                    + b"\n"
                )
                await asyncio.sleep(0.02)
                proc_3.stdout.push(b"")

                ev_err_3 = await asyncio.wait_for(queue.get(), timeout=1.0)
                assert ev_err_3.type == AgentStreamEventType.ERROR
                assert "replacement claude binary spawn failed" in ev_err_3.payload["message"]
                ev_fail_3 = await asyncio.wait_for(queue.get(), timeout=1.0)
                assert ev_fail_3.type == AgentStreamEventType.TURN_COMPLETED
                assert ev_fail_3.turn_id == "turn-eof-3"
                assert ev_fail_3.payload["status"] == "failed"
                assert native.turn_in_flight is False
                assert native._process is None
                assert native._reader_task is None

            # Turn 4: if active-turn EOF recovery spawns the replacement process
            # but writing the replayed stdin envelope fails (so the replacement
            # is terminated and _stdout_generation advances again), read_line()
            # must likewise receive a single terminal EOF on the latest
            # generation and fail the turn cleanly without hanging.
            proc_4 = _FakeProcess(stdout_lines=[])
            proc_5 = _FakeProcess(stdout_lines=[])

            async def fail_on_replacement_write(*args: Any, **kwargs: Any) -> _FakeProcess:
                spawn_cmds.append(list(args))
                if len(spawn_cmds) == 5:
                    return proc_4
                return proc_5

            def broken_write(_data: bytes) -> None:
                raise BrokenPipeError("replacement stdin closed during replay")

            monkeypatch.setattr(proc_5.stdin, "write", broken_write)

            with patch("asyncio.create_subprocess_exec", side_effect=fail_on_replacement_write):
                await tailer.send_message(
                    "turn replay write fail on eof", [], client_turn_id="turn-eof-4"
                )
                ev_start_4 = await asyncio.wait_for(queue.get(), timeout=1.0)
                assert ev_start_4.type == AgentStreamEventType.TURN_STARTED
                proc_4.stdout.push(
                    json.dumps(
                        {"type": "system", "subtype": "init", "session_id": "conv-active-eof"}
                    ).encode()
                    + b"\n"
                )
                await asyncio.sleep(0.02)
                proc_4.stdout.push(b"")

                ev_err_4 = await asyncio.wait_for(queue.get(), timeout=1.0)
                assert ev_err_4.type == AgentStreamEventType.ERROR
                assert "replacement stdin closed during replay" in ev_err_4.payload["message"]
                ev_fail_4 = await asyncio.wait_for(queue.get(), timeout=1.0)
                assert ev_fail_4.type == AgentStreamEventType.TURN_COMPLETED
                assert ev_fail_4.turn_id == "turn-eof-4"
                assert ev_fail_4.payload["status"] == "failed"
                assert native.turn_in_flight is False
                assert native._process is None
                assert native._reader_task is None
                assert proc_5._terminated is True
        finally:
            await tailer.stop()


@pytest.mark.asyncio
async def test_tailer_steer_fallback_clears_stale_tool_and_approval_wait_state(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """When native ``turn/steer`` fails and falls back to ``cancel_active_turn`` +
    ``send_message``, any active tool call or approval wait from the interrupted
    turn (including records consumed while ``turn/steer`` was in flight) must be
    cleared before the replacement provider turn starts."""
    from claude_hub.services.agent_stream.providers.contracts import ProviderRpcError
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )
    native = _codex_session()
    native._started = True
    native._process = cast(asyncio.subprocess.Process, _FakeProcess([]))
    native._thread_id = "th-fallback-clean"

    async def fake_rpc(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if method == "turn/start":
            return {"turn": {"id": f"tu-{params.get('threadId')}", "status": "running"}}
        if method == "turn/steer":
            raise ProviderRpcError("cannot steer active turn", code=-32000)
        if method == "turn/interrupt":
            native._notification_queue.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {
                        "threadId": "th-fallback-clean",
                        "turn": {"id": params.get("turnId"), "status": "interrupted"},
                    },
                }
            )
            return {}
        return {}

    native._send_request = fake_rpc  # type: ignore[method-assign]
    store = AgentStreamStore("ws-fb-clean", "sess-fb-clean")
    tailer = SessionTailer(
        workspace_id="ws-fb-clean",
        session_id="sess-fb-clean",
        adapter=CodexJsonlAdapter(),
        session_getter=lambda: native.session,
        store=store,
        native_transport=native,
    )
    queue = await tailer.subscribe()
    try:
        await tailer.send_message("turn 1", [], client_turn_id="turn-old")
        ev_start_1 = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert ev_start_1.type == AgentStreamEventType.TURN_STARTED

        # Old turn starts a commandExecution tool item ("old-command").
        native._notification_queue.put_nowait(
            {
                "jsonrpc": "2.0",
                "method": "item/started",
                "params": {
                    "threadId": "th-fallback-clean",
                    "turnId": "tu-th-fallback-clean",
                    "item": {
                        "id": "old-command",
                        "type": "commandExecution",
                        "command": "sleep 60",
                    },
                },
            }
        )
        ev_tool = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert ev_tool.type == AgentStreamEventType.TOOL_CALL_STARTED
        assert "old-command" in tailer._active_tool_call_ids
        assert tailer._waiting_for_external_activity() is True

        # Steer attempt fails turn/steer and falls back to turn/interrupt + turn/start.
        await tailer.send_message(
            "replacement turn", [], client_turn_id="turn-new", delivery="steer"
        )
        assert tailer._active_turn_id == "turn-new"
        assert "old-command" not in tailer._active_tool_call_ids
        assert tailer._blocking_approval_call_ids == set()
        assert tailer._waiting_for_external_activity() is False
    finally:
        await tailer.stop()


@pytest.mark.asyncio
async def test_claude_idle_reap_serialized_with_concurrent_send_message(
    monkeypatch: MonkeyPatch,
) -> None:
    """When ``reap_idle_process_if_expired`` races a concurrent ``send_message``
    at the TTL boundary, ``_send_lock`` serializes them so ``send_message``
    never writes to the dying ``proc_1`` stdin while ``_terminate_process`` is
    awaiting reader cancellation."""
    native = ClaudeNativeSession(_session(AgentType.CLAUDE))
    native.idle_process_ttl_s = 0.01
    monkeypatch.setattr(native, "_build_provider_env", AsyncMock(return_value={"PATH": "/bin"}))
    proc_1 = _FakeProcess(stdout_lines=[])
    proc_2 = _FakeProcess(stdout_lines=[])
    spawn_calls: list[list[str]] = []

    async def fake_exec(*args: Any, **kwargs: Any) -> _FakeProcess:
        spawn_calls.append(list(args))
        return proc_1 if len(spawn_calls) == 1 else proc_2

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        try:
            await native.send_message("turn 1", [])
            init_rec = {"type": "system", "subtype": "init", "session_id": "conv-reap-race"}
            proc_1.stdout.push(json.dumps(init_rec).encode() + b"\n")
            rec = await asyncio.wait_for(native.read_line(), timeout=1.0)
            assert rec is not None
            native.maybe_capture_conversation_id(rec)
            # Cancel background timer so we can deterministically race reap + send.
            native.acknowledge_turn_complete()
            native._cancel_idle_reap_timer()
            native._idle_since = time.monotonic() - 1.0

            reap_entered_terminate = asyncio.Event()
            orig_terminate = native._terminate_process

            async def slow_terminate(**_: Any) -> None:
                reap_entered_terminate.set()
                await asyncio.sleep(0.03)
                await orig_terminate(**_)

            monkeypatch.setattr(native, "_terminate_process", slow_terminate)

            reap_task = asyncio.create_task(
                native.reap_idle_process_if_expired(now=time.monotonic())
            )
            await asyncio.wait_for(reap_entered_terminate.wait(), timeout=1.0)

            # Start send_message while reap is mid-termination: send_message must
            # wait on _send_lock and then spawn proc_2 rather than writing to proc_1.
            send_task = asyncio.create_task(native.send_message("turn 2 concurrent", []))
            reaped = await asyncio.wait_for(reap_task, timeout=1.0)
            await asyncio.wait_for(send_task, timeout=1.0)

            assert reaped is True
            assert len(spawn_calls) == 2
            assert len(proc_1.stdin.written) == 1
            assert len(proc_2.stdin.written) == 1
            assert native._process is proc_2
            assert native.turn_in_flight is True
        finally:
            await native.stop()


@pytest.mark.asyncio
async def test_claude_steer_mid_drain_eof_replays_steered_uuid_on_replacement(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """If ``proc_1.stdin.drain()`` suspends under pipe backpressure during an
    active steer and ``proc_1`` hits unexpected EOF concurrently, active-turn
    EOF recovery respawns ``proc_2`` with ``--resume`` and replays the new
    steered envelope (carrying the steered UUID) so the turn completes cleanly."""
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )
    sess = _session(AgentType.CLAUDE).model_copy(
        update={
            "agent_session_id": "conv-steer-drain-eof",
            "agent_session_id_verified": True,
        }
    )
    native = ClaudeNativeSession(sess)
    monkeypatch.setattr(native, "_build_provider_env", AsyncMock(return_value={"PATH": "/bin"}))
    proc_1 = _FakeProcess(stdout_lines=[])
    proc_2 = _FakeProcess(stdout_lines=[])
    spawn_cmds: list[list[str]] = []

    async def fake_exec(*args: Any, **kwargs: Any) -> _FakeProcess:
        spawn_cmds.append(list(args))
        return proc_1 if len(spawn_cmds) == 1 else proc_2

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        store = AgentStreamStore("ws-steer-drain", "sess-steer-drain")
        tailer = SessionTailer(
            workspace_id="ws-steer-drain",
            session_id="sess-steer-drain",
            adapter=ClaudeJsonlAdapter(),
            session_getter=lambda: sess,
            store=store,
            native_transport=native,
        )
        queue = await tailer.subscribe()
        try:
            await tailer.send_message("initial prompt", [], client_turn_id="turn-1")
            ev_start_1 = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_start_1.type == AgentStreamEventType.TURN_STARTED
            first_uuid = native._input_message_uuid
            assert first_uuid is not None

            # proc_1 emits init so persistent stream is initialized.
            proc_1.stdout.push(
                json.dumps(
                    {"type": "system", "subtype": "init", "session_id": "conv-steer-drain-eof"}
                ).encode()
                + b"\n"
            )
            await asyncio.sleep(0.02)

            # Simulate pipe backpressure on proc_1.stdin.drain() during steer,
            # while proc_1 concurrently hits unexpected EOF on stdout.
            drain_entered = asyncio.Event()
            release_drain = asyncio.Event()

            async def backpressured_drain() -> None:
                drain_entered.set()
                await release_drain.wait()
                raise BrokenPipeError("pipe closed during steer drain")

            monkeypatch.setattr(proc_1.stdin, "drain", backpressured_drain)

            steer_task = asyncio.create_task(
                tailer.send_message(
                    "steered under backpressure",
                    [],
                    client_turn_id="turn-2",
                    delivery="steer",
                )
            )
            await asyncio.wait_for(drain_entered.wait(), timeout=1.0)
            steered_uuid = native._input_message_uuid
            assert steered_uuid is not None and steered_uuid != first_uuid

            # Concurrent unexpected EOF on proc_1 while proc_1.stdin.drain() is suspended!
            proc_1.stdout.push(b"")
            for _ in range(50):
                if len(spawn_cmds) >= 2:
                    break
                await asyncio.sleep(0.01)
            release_drain.set()
            await asyncio.wait_for(steer_task, timeout=1.0)

            assert len(spawn_cmds) == 2
            assert "--resume" in spawn_cmds[1]
            assert spawn_cmds[1][spawn_cmds[1].index("--resume") + 1] == "conv-steer-drain-eof"
            assert native._process is proc_2
            assert native._input_message_uuid == steered_uuid

            # Replacement proc_2 must have received the STEERED envelope with steered_uuid!
            assert len(proc_2.stdin.written) == 1
            replayed_envelope = json.loads(proc_2.stdin.written[0].decode("utf-8"))
            assert replayed_envelope["uuid"] == steered_uuid
            assert (
                replayed_envelope["message"]["content"][-1]["text"] == "steered under backpressure"
            )

            ev_cancel_1 = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_cancel_1.type == AgentStreamEventType.TURN_COMPLETED
            assert ev_cancel_1.turn_id == "turn-1"
            ev_start_2 = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_start_2.type == AgentStreamEventType.TURN_STARTED
            assert ev_start_2.turn_id == "turn-2"

            # proc_2 emits the response and result for steered_uuid; turn-2 completes cleanly.
            for rec in (
                {"type": "system", "subtype": "init", "session_id": "conv-steer-drain-eof"},
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg-steered-eof",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Steered recovery response"}],
                    },
                },
                {
                    "type": "result",
                    "subtype": "success",
                    "user_message_uuid": steered_uuid,
                },
            ):
                proc_2.stdout.push(json.dumps(rec).encode() + b"\n")

            ev_delta = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_delta.type == AgentStreamEventType.TEXT_DELTA
            assert ev_delta.payload["text"] == "Steered recovery response"
            ev_done = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev_done.type == AgentStreamEventType.TURN_COMPLETED
            assert ev_done.turn_id == "turn-2"
            assert ev_done.payload["status"] == "completed"
            assert native.turn_in_flight is False
        finally:
            release_drain.set()
            await tailer.stop()

    # Phase 2: Real OS pipe backpressure regression where _terminate_process
    # during _run_eof_recovery breaks the real proc_1.stdin.drain() BEFORE
    # self._process is assigned the replacement subprocess, verifying no
    # fallback duplicate spawn, no turn_id=None text_delta, and zero leaked
    # child processes after tailer.stop().
    import sys

    real_dir = tmp_path / "real_bp"
    real_dir.mkdir(parents=True, exist_ok=True)
    fake_claude_script = real_dir / "fake_claude.py"
    spawn_log = real_dir / "spawns.jsonl"
    fake_claude_script.write_text(
        """import json, os, signal, sys, time

mode_file = sys.argv[1]
spawn_log = sys.argv[2]
with open(spawn_log, "a", encoding="utf-8") as f:
    f.write(json.dumps({"pid": os.getpid(), "argv": sys.argv[3:]}) + "\\n")
    f.flush()

mode = "first"
if os.path.exists(mode_file):
    mode = "second"
else:
    with open(mode_file, "w", encoding="utf-8") as f:
        f.write("started")

if mode == "first":
    line = sys.stdin.buffer.readline()
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "conv-real-bp"}) + "\\n")
    sys.stdout.flush()
    # Do NOT read further from stdin so a large steering write hits real OS pipe backpressure.
    # Wait until the test signals us to close stdout (triggering active-turn EOF recovery while
    # keeping the process alive briefly so _terminate_process is what breaks stdin.drain()).
    trigger_eof = mode_file + ".eof"
    while not os.path.exists(trigger_eof):
        time.sleep(0.01)
    sys.stdout.close()
    os.close(1)
    time.sleep(5.0)
else:
    line = sys.stdin.buffer.readline()
    env = json.loads(line.decode("utf-8"))
    uid = env.get("uuid")
    text = env["message"]["content"][-1]["text"]
    with open(spawn_log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"pid": os.getpid(), "received_uuid": uid, "text_len": len(text)}) + "\\n")
        f.flush()
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "conv-real-bp"}) + "\\n")
    sys.stdout.write(json.dumps({
        "type": "assistant",
        "message": {
            "id": "msg-real-bp",
            "role": "assistant",
            "content": [{"type": "text", "text": "Single recovered reply"}],
        },
    }) + "\\n")
    sys.stdout.write(json.dumps({"type": "result", "subtype": "success", "user_message_uuid": uid}) + "\\n")
    sys.stdout.flush()
    # Stay alive as a warm persistent process until stdin closes or SIGTERM arrives.
    while sys.stdin.buffer.readline():
        pass
""",
        encoding="utf-8",
    )
    mode_file = real_dir / "mode_marker"
    sess_bp = _session(AgentType.CLAUDE).model_copy(
        update={
            "agent_session_id": "conv-real-bp",
            "agent_session_id_verified": True,
        }
    )
    native_bp = ClaudeNativeSession(sess_bp)
    monkeypatch.setattr(native_bp, "_build_provider_env", AsyncMock(return_value={"PATH": "/bin"}))
    orig_build_cmd = native_bp._build_command

    def custom_build_cmd(settings_path: Optional[Path] = None) -> list[str]:
        base = orig_build_cmd(settings_path)
        return [
            sys.executable,
            "-u",
            str(fake_claude_script),
            str(mode_file),
            str(spawn_log),
            *base,
        ]

    monkeypatch.setattr(native_bp, "_build_command", custom_build_cmd)

    orig_spawn_sub = native_bp._spawn_subprocess
    spawned_procs: list[asyncio.subprocess.Process] = []

    async def delayed_spawn_sub(
        cmd: list[str], env: Optional[Dict[str, str]]
    ) -> asyncio.subprocess.Process:
        if len(spawned_procs) >= 1:
            await asyncio.sleep(0.05)
        proc = await orig_spawn_sub(cmd, env)
        spawned_procs.append(proc)
        return proc

    monkeypatch.setattr(native_bp, "_spawn_subprocess", delayed_spawn_sub)

    store_bp = AgentStreamStore("ws-real-bp", "sess-real-bp")
    tailer_bp = SessionTailer(
        workspace_id="ws-real-bp",
        session_id="sess-real-bp",
        adapter=ClaudeJsonlAdapter(),
        session_getter=lambda: sess_bp,
        store=store_bp,
        native_transport=native_bp,
    )
    queue_bp = await tailer_bp.subscribe()
    try:
        await tailer_bp.send_message("first turn", [], client_turn_id="turn-bp-1")
        ev_start_1 = await asyncio.wait_for(queue_bp.get(), timeout=2.0)
        assert ev_start_1.type == AgentStreamEventType.TURN_STARTED

        for _ in range(100):
            if native_bp._persistent_stream_initialized:
                break
            await asyncio.sleep(0.01)
        assert native_bp._persistent_stream_initialized is True

        large_steer_text = "STEER_PAYLOAD_" + ("x" * (512 * 1024))
        steer_task = asyncio.create_task(
            tailer_bp.send_message(
                large_steer_text,
                [],
                client_turn_id="turn-bp-2",
                delivery="steer",
            )
        )
        ev_cancel_1 = await asyncio.wait_for(queue_bp.get(), timeout=2.0)
        assert ev_cancel_1.type == AgentStreamEventType.TURN_COMPLETED
        assert ev_cancel_1.turn_id == "turn-bp-1"
        ev_start_2 = await asyncio.wait_for(queue_bp.get(), timeout=2.0)
        assert ev_start_2.type == AgentStreamEventType.TURN_STARTED
        assert ev_start_2.turn_id == "turn-bp-2"
        await asyncio.sleep(0.03)
        steered_uuid_bp = native_bp._input_message_uuid
        assert steered_uuid_bp is not None

        Path(str(mode_file) + ".eof").write_text("eof", encoding="utf-8")

        await asyncio.wait_for(steer_task, timeout=5.0)
        ev_delta = await asyncio.wait_for(queue_bp.get(), timeout=5.0)
        assert ev_delta.type == AgentStreamEventType.TEXT_DELTA
        assert ev_delta.payload["text"] == "Single recovered reply"
        assert ev_delta.turn_id == "turn-bp-2"

        ev_done = await asyncio.wait_for(queue_bp.get(), timeout=5.0)
        assert ev_done.type == AgentStreamEventType.TURN_COMPLETED
        assert ev_done.turn_id == "turn-bp-2"
        assert ev_done.payload["status"] == "completed"
        assert ev_done.payload["assistant_text"] == "Single recovered reply"

        assert len(spawned_procs) == 2
        log_entries = [
            json.loads(line)
            for line in spawn_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        received_entries = [e for e in log_entries if "received_uuid" in e]
        assert len(received_entries) == 1
        assert received_entries[0]["received_uuid"] == steered_uuid_bp

        persisted = await store_bp.read_since(0, 100, compact=False)
        text_deltas = [e for e in persisted.events if e.type == AgentStreamEventType.TEXT_DELTA]
        assert len(text_deltas) == 1
        assert text_deltas[0].turn_id == "turn-bp-2"
        terminals_turn_2 = [
            e
            for e in persisted.events
            if e.type == AgentStreamEventType.TURN_COMPLETED and e.turn_id == "turn-bp-2"
        ]
        assert len(terminals_turn_2) == 1
    finally:
        await tailer_bp.stop()
        for p in spawned_procs:
            assert p.returncode is not None


def test_cursor_preload_sanitizes_no_proxy_and_logs_init_shared_services_diagnostic() -> None:
    import os
    import shutil
    import subprocess

    from claude_hub.services.agent_stream.providers.cursor_helpers import _inject_acp_preload_env

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node required for the Cursor preload")
    script = r"""
    const assert = require('node:assert/strict');
    const hooks = globalThis.__claudeHubCursorAcpPreload;
    assert.equal(process.env.NO_PROXY, 'localhost,127.0.0.1,::1');
    assert.equal(process.env.no_proxy, 'localhost,127.0.0.1,::1');

    class FakeAgent {
      constructor() {
        this.authConfig = {
          async initSharedServices() {
            throw new Error('Invalid NO_PROXY pattern.');
          },
        };
      }
      async loadSession() {
        return await this.authConfig.initSharedServices();
      }
    }
    hooks.patchCursorAcpAgentClass(FakeAgent);
    (async () => {
      process.env.NO_PROXY = 'localhost,::1,   ';
      const agent = new FakeAgent();
      await assert.rejects(() => agent.loadSession(), /Invalid NO_PROXY pattern/);
      assert.equal(process.env.NO_PROXY, 'localhost,::1');
      console.log(JSON.stringify({ ok: true, noProxy: process.env.NO_PROXY }));
    })().catch((e) => {
      console.error(e);
      process.exitCode = 1;
    });
    """
    env = _inject_acp_preload_env(
        {
            **os.environ,
            "NO_PROXY": "localhost,127.0.0.1,::1,                  ",
            "no_proxy": "localhost,127.0.0.1,::1,                  ",
        }
    )
    result = subprocess.run(
        [node, "-e", script, "acp"], env=env, capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip())["ok"] is True
    assert "[cursor-acp-init] Invalid NO_PROXY pattern." in result.stderr


@pytest.mark.asyncio
async def test_cursor_acp_session_load_services_init_backoff_and_session_new_fallback_with_seed(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """Verify:
    1. When session/load fails with -32603 (session_services_initialization) on
       attempt 0 and on attempt 1's first session/load, but succeeds on the
       in-process backoff retry on attempt 1, the original sessionId is resumed.
    2. When session/load fails with -32603 across all retries, CursorSession
       falls back to session/new on the live process, persists the new
       sessionId, and seeds prior conversation history from AgentStreamStore.
    3. When both session/load and fallback session/new fail, start() raises the
       session/load error and preserves the original conversation binding."""
    from datetime import datetime, timezone

    from claude_hub.services.agent_stream.store import AgentStreamStore

    cursor_module = importlib.import_module("claude_hub.services.agent_stream.providers.cursor")
    monkeypatch.setattr(cursor_module, "_ACP_STARTUP_RETRY_DELAY_S", 0.01)
    monkeypatch.setattr(cursor_module, "_is_empty_acp_shell", lambda *args: False)
    monkeypatch.setattr(cursor_module, "_migrate_legacy_cli_store_for_acp", lambda *args: None)
    monkeypatch.setattr(
        importlib.import_module("claude_hub.services.workspace_manager"), "STATE_ROOT", tmp_path
    )

    # Case 1: in-process backoff retry on attempt 1 recovers the original sessionId.
    sess1 = _session(AgentType.CURSOR)
    sess1.agent_session_id = "verified-existing-sid"
    sess1.agent_session_id_verified = True
    persisted1: List[str] = []
    native1 = CursorNativeSession(sess1, conversation_id_persist=persisted1.append)
    native1._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]

    p1_first = _InteractiveAcpProc(session_id="unused")
    p1_second = _InteractiveAcpProc(session_id="unused-new")
    p1_second_loads = 0

    def reject_all_loads(proc: _InteractiveAcpProc, msg: Dict[str, Any]) -> None:
        if msg.get("method") == "session/load":
            proc.requests.append(msg)
            proc.stdout.push_json(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "error": {
                        "code": -32603,
                        "message": "Internal error",
                        "data": {"detail": "Failed to initialize session services"},
                    },
                }
            )
            return
        proc._on_stdin(msg)

    def reject_first_load_on_second(msg: Dict[str, Any]) -> None:
        nonlocal p1_second_loads
        if msg.get("method") == "session/load":
            p1_second_loads += 1
            if p1_second_loads == 1:
                reject_all_loads(p1_second, msg)
                return
        p1_second._on_stdin(msg)

    p1_first.stdin._handler = lambda msg: reject_all_loads(p1_first, msg)
    p1_second.stdin._handler = reject_first_load_on_second
    native1._spawn_subprocess = AsyncMock(side_effect=[p1_first, p1_second])  # type: ignore[method-assign]
    try:
        await native1.start()
        assert native1.active_thread_id == "verified-existing-sid"
        assert p1_second_loads == 2
        assert not any(r.get("method") == "session/new" for r in p1_second.requests)
        assert persisted1 == []
    finally:
        await native1.stop()

    # Case 2: persistent session/load -32603 falls back to session/new, writes
    # durable seed_sidecar, survives model/mode/service restarts while the new
    # ACP session is still a store.db-less empty shell (meta.json only), and
    # injects + cleans up the seed on the first real user prompt.
    from claude_hub.services.agent_stream.fork_seed import read_seed_sidecar
    from claude_hub.services.agent_stream.providers.cursor_helpers import _is_empty_acp_shell

    monkeypatch.setattr(cursor_module, "_is_empty_acp_shell", _is_empty_acp_shell)
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    config_dir = tmp_path / "cursor-config"
    orig_shell = config_dir / "acp-sessions" / "corrupted-or-broken-sid"
    orig_shell.mkdir(parents=True, exist_ok=True)
    (orig_shell / "meta.json").write_text(json.dumps({"cwd": str(ws_dir)}), encoding="utf-8")
    (orig_shell / "store.db").write_bytes(b"existing-store")
    env2 = {
        "HOME": str(tmp_path),
        "CURSOR_CONFIG_DIR": str(config_dir),
        "PATH": "/bin",
    }

    sess2 = _session(AgentType.CURSOR).model_copy(update={"workspace_path": str(ws_dir)})
    sess2.agent_session_id = "corrupted-or-broken-sid"
    sess2.agent_session_id_verified = True
    store2 = AgentStreamStore(sess2.workspace_id, sess2.id)
    now = datetime.now(timezone.utc)
    await store2.append(
        AgentStreamEvent(
            session_id=sess2.id,
            tab_id=sess2.tab_id or "",
            stream_sequence=-1,
            created_at=now,
            agent_type=AgentType.CURSOR,
            type=AgentStreamEventType.TURN_STARTED,
            turn_id="prior-turn-1",
            payload={"summary": "verify d mix shrink"},
        )
    )
    await store2.append(
        AgentStreamEvent(
            session_id=sess2.id,
            tab_id=sess2.tab_id or "",
            stream_sequence=-1,
            created_at=now,
            agent_type=AgentType.CURSOR,
            type=AgentStreamEventType.TEXT_DELTA,
            turn_id="prior-turn-1",
            payload={"text": "shrink check passed"},
        )
    )
    await store2.append(
        AgentStreamEvent(
            session_id=sess2.id,
            tab_id=sess2.tab_id or "",
            stream_sequence=-1,
            created_at=now,
            agent_type=AgentType.CURSOR,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="prior-turn-1",
            payload={"status": "completed"},
        )
    )

    def make_shell_proc(new_sid: str) -> _InteractiveAcpProc:
        proc = _InteractiveAcpProc(session_id=new_sid)

        def handle(msg: Dict[str, Any]) -> None:
            method = msg.get("method")
            if method == "session/load":
                proc.requests.append(msg)
                target_sid = msg.get("params", {}).get("sessionId", "")
                db_path = config_dir / "acp-sessions" / target_sid / "store.db"
                if not db_path.exists():
                    # Real Cursor CLI returns -32602 Session not found when store.db is absent.
                    proc.stdout.push_json(
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "error": {
                                "code": -32602,
                                "message": f"Session not found: {target_sid}",
                            },
                        }
                    )
                    return
                reject_all_loads(proc, msg)
                return
            if method == "session/new":
                shell_dir = config_dir / "acp-sessions" / new_sid
                shell_dir.mkdir(parents=True, exist_ok=True)
                (shell_dir / "meta.json").write_text(
                    json.dumps({"cwd": str(ws_dir)}), encoding="utf-8"
                )
            proc._on_stdin(msg)

        proc.stdin._handler = handle
        return proc

    persisted2: List[str] = []

    def persist2(cid: str) -> None:
        persisted2.append(cid)
        sess2.agent_session_id = cid
        sess2.agent_session_id_verified = True

    native2 = CursorNativeSession(sess2, conversation_id_persist=persist2)
    native2._build_provider_env = AsyncMock(return_value=env2)  # type: ignore[method-assign]
    p2_first = make_shell_proc("unused")
    p2_second = make_shell_proc("fallback-new-sid-1")
    p2_third = make_shell_proc("fallback-new-sid-2")
    p2_fourth = make_shell_proc("fallback-new-sid-3")
    native2._spawn_subprocess = AsyncMock(side_effect=[p2_first, p2_second, p2_third])  # type: ignore[method-assign]
    try:
        await native2.start()
        assert native2.active_thread_id == "fallback-new-sid-1"
        assert persisted2 == ["fallback-new-sid-1"]
        sidecar = read_seed_sidecar(sess2.workspace_id, sess2.id)
        assert sidecar is not None
        assert "User: verify d mix shrink" in sidecar
        assert "Assistant: shrink check passed" in sidecar

        # Restarting (e.g. model/mode switch) BEFORE the first prompt must treat
        # the store.db-less fallback-new-sid-1 as an empty shell and call
        # session/new instead of hitting -32602 on session/load.
        await native2.restart_for_recovery()
        assert native2.active_thread_id == "fallback-new-sid-2"
        assert not any(r.get("method") == "session/load" for r in p2_third.requests)
        assert persisted2 == ["fallback-new-sid-1", "fallback-new-sid-2"]
        assert read_seed_sidecar(sess2.workspace_id, sess2.id) == sidecar
    finally:
        await native2.stop()

    # Recreating CursorNativeSession from scratch (e.g. after service restart or
    # idle eviction) before the first prompt also recovers the sidecar seed and
    # replaces the store.db-less shell via session/new.
    native2_restarted = CursorNativeSession(sess2, conversation_id_persist=persist2)
    native2_restarted._build_provider_env = AsyncMock(return_value=env2)  # type: ignore[method-assign]
    native2_restarted._spawn_subprocess = AsyncMock(return_value=p2_fourth)  # type: ignore[method-assign]
    try:
        await native2_restarted.start()
        assert native2_restarted.active_thread_id == "fallback-new-sid-3"
        assert not any(r.get("method") == "session/load" for r in p2_fourth.requests)
        await native2_restarted.send_message("continue verification", [])
        prompt_req = next(r for r in p2_fourth.requests if r.get("method") == "session/prompt")
        sent_text = prompt_req["params"]["prompt"][-1]["text"]
        assert "<<<FORK_SEED_HISTORY_V1>>>" in sent_text
        assert "User: verify d mix shrink" in sent_text
        assert sent_text.endswith("continue verification")
        assert read_seed_sidecar(sess2.workspace_id, sess2.id) is None
        p2_fourth.stdout.push_json(
            {"jsonrpc": "2.0", "id": prompt_req["id"], "result": {"stopReason": "end_turn"}}
        )
        await asyncio.wait_for(native2_restarted.read_line(), timeout=1.0)
        native2_restarted.acknowledge_turn_complete()
    finally:
        await native2_restarted.stop()

    # Case 2b: when prior events have no recoverable text turns, fallback to
    # session/new defers overwriting persisted conversation_id until the first
    # prompt is submitted.
    sess2b = _session(AgentType.CURSOR).model_copy(update={"workspace_path": str(ws_dir)})
    sess2b.id = "sess-no-text-seed"
    sess2b.agent_session_id = "corrupted-or-broken-sid"
    sess2b.agent_session_id_verified = True
    store2b = AgentStreamStore(sess2b.workspace_id, sess2b.id)
    await store2b.append(
        AgentStreamEvent(
            session_id=sess2b.id,
            tab_id=sess2b.tab_id or "",
            stream_sequence=-1,
            created_at=now,
            agent_type=AgentType.CURSOR,
            type=AgentStreamEventType.TURN_COMPLETED,
            turn_id="prior-empty-turn",
            payload={"status": "completed"},
        )
    )
    persisted2b: List[str] = []
    native2b = CursorNativeSession(sess2b, conversation_id_persist=persisted2b.append)
    native2b._build_provider_env = AsyncMock(return_value=env2)  # type: ignore[method-assign]
    p2b_first = make_shell_proc("unused")
    p2b_second = make_shell_proc("deferred-new-sid")
    native2b._spawn_subprocess = AsyncMock(side_effect=[p2b_first, p2b_second])  # type: ignore[method-assign]
    try:
        await native2b.start()
        assert native2b.active_thread_id == "deferred-new-sid"
        assert persisted2b == []
        await native2b.send_message("first turn after empty fallback", [])
        assert persisted2b == ["deferred-new-sid"]
        prompt_req_b = next(r for r in p2b_second.requests if r.get("method") == "session/prompt")
        p2b_second.stdout.push_json(
            {"jsonrpc": "2.0", "id": prompt_req_b["id"], "result": {"stopReason": "end_turn"}}
        )
        await asyncio.wait_for(native2b.read_line(), timeout=1.0)
        native2b.acknowledge_turn_complete()
    finally:
        await native2b.stop()

    monkeypatch.setattr(cursor_module, "_is_empty_acp_shell", lambda *args: False)

    # Case 3: if both session/load and fallback session/new fail with -32603,
    # start() surfaces the session/load failure and preserves the original id.
    sess3 = _session(AgentType.CURSOR)
    sess3.agent_session_id = "keep-original-sid"
    sess3.agent_session_id_verified = True
    persisted3: List[str] = []
    native3 = CursorNativeSession(sess3, conversation_id_persist=persisted3.append)
    native3._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]
    p3_first = _InteractiveAcpProc(session_id="unused")
    p3_second = _InteractiveAcpProc(session_id="unused")

    def reject_load_and_new(proc: _InteractiveAcpProc, msg: Dict[str, Any]) -> None:
        if msg.get("method") in ("session/load", "session/new"):
            proc.requests.append(msg)
            proc.stdout.push_json(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "error": {
                        "code": -32603,
                        "message": "Internal error",
                        "data": {"detail": "Failed to initialize session services"},
                    },
                }
            )
            return
        proc._on_stdin(msg)

    p3_first.stdin._handler = lambda msg: reject_load_and_new(p3_first, msg)
    p3_second.stdin._handler = lambda msg: reject_load_and_new(p3_second, msg)
    native3._spawn_subprocess = AsyncMock(side_effect=[p3_first, p3_second])  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="session/load: session_services_initialization"):
            await native3.start()
        assert native3.active_thread_id == "keep-original-sid"
        assert persisted3 == []
    finally:
        await native3.stop()


@pytest.mark.asyncio
async def test_codex_disk_catalog_upgrade_invalidates_discovered_cache_and_restarts_on_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When models_cache.json gains new models after an earlier CLI discovery,
    both the shared discovered-catalog cache and an already-started session
    refresh so new models surface at top priority and trigger a clean app-server
    restart before turn dispatch."""
    import claude_hub.services.agent_stream.providers.codex as codex_provider

    monkeypatch.setattr(codex_provider, "_DISCOVERED_CATALOG_CACHE", {})
    cache_file = tmp_path / "models_cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-example-model-legacy",
                        "display_name": "Legacy Model",
                        "visibility": "list",
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    class _RealSubprocessMarker(asyncio.subprocess.Process):
        def __init__(self) -> None:
            pass

    rpc_generation = 1
    rpc_calls = 0

    async def fake_send_request(
        self: CodexNativeSession, method: str, params: Dict[str, Any]
    ) -> Any:
        nonlocal rpc_calls
        if method == "model/list":
            rpc_calls += 1
            if rpc_generation == 1:
                return {
                    "data": [
                        {
                            "model": "gpt-example-model-legacy",
                            "displayName": "Legacy Model",
                            "defaultReasoningEffort": "low",
                            "supportedReasoningEfforts": [
                                {"reasoningEffort": "low"},
                                {"reasoningEffort": "high"},
                            ],
                        }
                    ]
                }
            return {
                "data": [
                    {
                        "model": "gpt-example-model-nextgen",
                        "displayName": "NextGen Model",
                        "defaultReasoningEffort": "low",
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": "low"},
                            {"reasoningEffort": "high"},
                            {"reasoningEffort": "ultra"},
                        ],
                    },
                    {
                        "model": "gpt-example-model-legacy",
                        "displayName": "Legacy Model",
                        "defaultReasoningEffort": "low",
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": "low"},
                            {"reasoningEffort": "high"},
                        ],
                    },
                ]
            }
        return {"data": []}

    monkeypatch.setattr(CodexNativeSession, "_send_request", fake_send_request)

    first = _codex_session()
    first.session.env = {"CODEX_HOME": str(tmp_path)}
    first.start = AsyncMock()  # type: ignore[method-assign]
    first._started = True
    first._process = _RealSubprocessMarker()
    first._mode_discovery_attempted = True

    await first.prepare_capabilities()
    if first._model_discovery_task is not None:
        await first._model_discovery_task
    assert [m.id for m in first.capabilities().available_models][0] == "gpt-example-model-legacy"
    assert rpc_calls == 1

    # Upgrade on-disk models_cache.json with a newly released top-priority model.
    rpc_generation = 2
    cache_file.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-example-model-nextgen",
                        "display_name": "NextGen Model",
                        "visibility": "list",
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [
                            {"effort": "low"},
                            {"effort": "high"},
                            {"effort": "ultra"},
                        ],
                    },
                    {
                        "slug": "gpt-example-model-legacy",
                        "display_name": "Legacy Model",
                        "visibility": "list",
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    # A new session must not reuse the stale pre-upgrade _DISCOVERED_CATALOG_CACHE.
    second = _codex_session()
    second.session.env = {"CODEX_HOME": str(tmp_path)}
    second.start = AsyncMock()  # type: ignore[method-assign]
    second._started = True
    second._process = _RealSubprocessMarker()
    second._mode_discovery_attempted = True
    await second.prepare_capabilities()
    if second._model_discovery_task is not None:
        await second._model_discovery_task
    assert [m.id for m in second.capabilities().available_models][:2] == [
        "gpt-example-model-nextgen",
        "gpt-example-model-legacy",
    ]
    assert rpc_calls == 2

    # Selecting the newly cached model on the older running session triggers a
    # recovery restart in _prepare_for_send before turn dispatch, and polling
    # capabilities refreshes its catalog ordering.
    first.update_env({"CODEX_HOME": str(tmp_path), "CODEX_MODEL": "gpt-example-model-nextgen"})
    first._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]
    first.restart_for_recovery = AsyncMock()  # type: ignore[method-assign]
    await first._prepare_for_send()
    first.restart_for_recovery.assert_awaited_once_with()  # type: ignore[attr-defined]
    assert first._provider_model_options is None

    await first.prepare_capabilities()
    assert [m.id for m in first.capabilities().available_models][:2] == [
        "gpt-example-model-nextgen",
        "gpt-example-model-legacy",
    ]


@pytest.mark.asyncio
async def test_codex_disk_catalog_busy_session_defers_restart_without_polluting_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a turn is in flight (or send_lock is held), prepare_capabilities()
    merges newly cached disk models without resetting _discovered_disk_model_ids,
    calling model/list on the old process, or polluting _DISCOVERED_CATALOG_CACHE
    under the new disk_ids key; once idle, it restarts and refreshes cleanly."""
    import claude_hub.services.agent_stream.providers.codex as codex_provider

    monkeypatch.setattr(codex_provider, "_DISCOVERED_CATALOG_CACHE", {})
    cache_file = tmp_path / "models_cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-example-model-legacy",
                        "display_name": "Legacy Model",
                        "visibility": "list",
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    class _RealSubprocessMarker(asyncio.subprocess.Process):
        def __init__(self) -> None:
            pass

    rpc_generation = 1
    rpc_calls = 0

    async def fake_send_request(
        self: CodexNativeSession, method: str, params: Dict[str, Any]
    ) -> Any:
        nonlocal rpc_calls
        if method == "model/list":
            rpc_calls += 1
            if rpc_generation == 1:
                return {
                    "data": [
                        {
                            "model": "gpt-example-model-legacy",
                            "displayName": "Legacy Model",
                            "defaultReasoningEffort": "low",
                            "supportedReasoningEfforts": [
                                {"reasoningEffort": "low"},
                                {"reasoningEffort": "high"},
                            ],
                        }
                    ]
                }
            return {
                "data": [
                    {
                        "model": "gpt-example-model-nextgen",
                        "displayName": "NextGen Model",
                        "defaultReasoningEffort": "low",
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": "low"},
                            {"reasoningEffort": "high"},
                        ],
                    },
                    {
                        "model": "gpt-example-model-legacy",
                        "displayName": "Legacy Model",
                        "defaultReasoningEffort": "low",
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": "low"},
                            {"reasoningEffort": "high"},
                        ],
                    },
                ]
            }
        return {"data": []}

    monkeypatch.setattr(CodexNativeSession, "_send_request", fake_send_request)

    sess = _codex_session()
    sess.session.env = {"CODEX_HOME": str(tmp_path)}
    sess.start = AsyncMock()  # type: ignore[method-assign]
    sess.restart_for_recovery = AsyncMock()  # type: ignore[method-assign]
    sess._started = True
    sess._process = _RealSubprocessMarker()
    sess._mode_discovery_attempted = True

    await sess.prepare_capabilities()
    if sess._model_discovery_task is not None:
        await sess._model_discovery_task
    assert sess._discovered_disk_model_ids == ("gpt-example-model-legacy",)
    assert rpc_calls == 1

    # Upgrade models_cache.json while the session has a turn in flight ( process still at gen 1 ).
    cache_file.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-example-model-nextgen",
                        "display_name": "NextGen Model",
                        "visibility": "list",
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                    },
                    {
                        "slug": "gpt-example-model-legacy",
                        "display_name": "Legacy Model",
                        "visibility": "list",
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    sess._turn_in_flight = True
    await sess.prepare_capabilities()
    # Must NOT restart, must NOT call model/list on the old process, and must NOT
    # overwrite _discovered_disk_model_ids or populate _DISCOVERED_CATALOG_CACHE
    # under the new disk_ids key.
    sess.restart_for_recovery.assert_not_awaited()  # type: ignore[attr-defined]
    assert rpc_calls == 1
    assert sess._discovered_disk_model_ids == ("gpt-example-model-legacy",)
    new_key = sess._discovered_catalog_cache_key(
        ("gpt-example-model-nextgen", "gpt-example-model-legacy")
    )
    assert new_key not in codex_provider._DISCOVERED_CATALOG_CACHE
    # Yet the merged catalog still includes the new disk model behind the active provider list.
    assert {m.id for m in sess.capabilities().available_models} >= {
        "gpt-example-model-legacy",
        "gpt-example-model-nextgen",
    }

    # Now finish the turn and allow the recovery restart to advance rpc_generation to 2.
    sess._turn_in_flight = False

    async def _advance_gen() -> None:
        nonlocal rpc_generation
        rpc_generation = 2

    sess.restart_for_recovery = AsyncMock(side_effect=_advance_gen)  # type: ignore[method-assign]
    await sess.prepare_capabilities()
    if sess._model_discovery_task is not None:
        await sess._model_discovery_task
    sess.restart_for_recovery.assert_awaited_once_with()  # type: ignore[attr-defined]
    assert rpc_calls == 2
    assert sess._discovered_disk_model_ids == (
        "gpt-example-model-nextgen",
        "gpt-example-model-legacy",
    )
    assert [m.id for m in sess.capabilities().available_models][:2] == [
        "gpt-example-model-nextgen",
        "gpt-example-model-legacy",
    ]


@pytest.mark.asyncio
async def test_codex_disk_catalog_send_lock_race_and_cache_only_model_no_repeat_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1) prepare_capabilities() serializes with _send_lock and aborts restart if
    a concurrent send_message() already started a turn while waiting for the lock.
    2) Selecting a cache-only model that was already present in
    _discovered_disk_model_ids at discovery time does not repeatedly restart a
    healthy app-server on every turn."""
    import claude_hub.services.agent_stream.providers.codex as codex_provider

    monkeypatch.setattr(codex_provider, "_DISCOVERED_CATALOG_CACHE", {})
    cache_file = tmp_path / "models_cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-example-model-legacy",
                        "display_name": "Legacy Model",
                        "visibility": "list",
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                    },
                    {
                        "slug": "gpt-example-cache-only",
                        "display_name": "Cache Only Model",
                        "visibility": "list",
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    class _RealSubprocessMarker(asyncio.subprocess.Process):
        def __init__(self) -> None:
            pass

    async def fake_send_request(
        self: CodexNativeSession, method: str, params: Dict[str, Any]
    ) -> Any:
        if method == "model/list":
            # Live model/list omits gpt-example-cache-only even though it is in models_cache.json.
            return {
                "data": [
                    {
                        "model": "gpt-example-model-legacy",
                        "displayName": "Legacy Model",
                        "defaultReasoningEffort": "low",
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": "low"},
                            {"reasoningEffort": "high"},
                        ],
                    }
                ]
            }
        return {"data": []}

    monkeypatch.setattr(CodexNativeSession, "_send_request", fake_send_request)

    sess = _codex_session()
    sess.session.env = {
        "CODEX_HOME": str(tmp_path),
        "CODEX_MODEL": "gpt-example-cache-only",
    }
    sess.start = AsyncMock()  # type: ignore[method-assign]
    sess.restart_for_recovery = AsyncMock()  # type: ignore[method-assign]
    sess._build_provider_env = AsyncMock(return_value={"PATH": "/bin"})  # type: ignore[method-assign]
    sess._started = True
    sess._process = _RealSubprocessMarker()
    sess._mode_discovery_attempted = True

    await sess.prepare_capabilities()
    if sess._model_discovery_task is not None:
        await sess._model_discovery_task
    assert sess._discovered_disk_model_ids == (
        "gpt-example-model-legacy",
        "gpt-example-cache-only",
    )

    # Multiple sends with the cache-only model must NOT restart the healthy app-server.
    await sess._prepare_for_send()
    await sess._prepare_for_send()
    sess.restart_for_recovery.assert_not_awaited()  # type: ignore[attr-defined]

    # Now add a new model to models_cache.json while _send_lock is held by a concurrent send.
    cache_file.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-example-model-nextgen",
                        "display_name": "NextGen Model",
                        "visibility": "list",
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                    },
                    {
                        "slug": "gpt-example-model-legacy",
                        "display_name": "Legacy Model",
                        "visibility": "list",
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    async with sess._send_lock:
        await sess.prepare_capabilities()
    sess.restart_for_recovery.assert_not_awaited()  # type: ignore[attr-defined]
    assert sess._discovered_disk_model_ids == (
        "gpt-example-model-legacy",
        "gpt-example-cache-only",
    )
