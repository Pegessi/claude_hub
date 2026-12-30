"""Tests for 4009 smooth connection handoff, Companion dynamic prompt injection,
and the optional Wake-Word + Follow-Up continuous conversation state machine.
"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from claude_hub.api import voice as voice_api
from claude_hub.models.goal_run import GoalRun, GoalRunStatus
from claude_hub.models.schemas import (
    AgentType,
    TaskLifecycleMark,
    TaskPhase,
    TaskProgressSnapshot,
    TaskProgressState,
    TaskSourceReference,
    WorkspaceTask,
    WorkspaceTaskStatus,
)
from claude_hub.services.voice import (
    CompanionLLMSelection,
    VoiceCompanion,
    VoicePreferencesStore,
    VoiceSettings,
    WakeWordPolicy,
    build_companion_system_prompt,
    is_wake_dismiss_phrase,
    match_wake_utterance,
    normalize_wake_words,
    sanitize_companion_context,
)
from claude_hub.services.voice.activity import ActivitySnapshot
from claude_hub.services.voice.companion import SYSTEM_PROMPT
from claude_hub.services.voice.engine import Speech
from tests.test_voice_intent_barge_in import LOUD, QUIET, ScriptedEngine
from tests.test_voice_mode import (
    FakeBridge,
    FakeEngine,
    FakeSegmenter,
    _event,
    _has,
    _receive_until,
    _session,
    _stop,
    _ticket,
    _until,
    voice_app,
)

# ---- 1. Connection Mutual Exclusion & Smooth Handoff ------------------------


def test_rapid_same_tab_mode_switch_preserves_history_and_evicts_old_socket(voice_app):
    client, _ = voice_app
    t_direct = _ticket(client, "tab", mode="direct")
    t_comp = _ticket(client, "tab", mode="companion")
    t_comp_2 = _ticket(client, "tab", mode="companion")

    with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={t_direct}") as ws_direct:
        assert ws_direct.receive_json()["mode"] == "direct"
        with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={t_comp}") as ws_comp:
            ready = ws_comp.receive_json()
            assert ready["type"] == "ready" and ready["mode"] == "companion"
            assert ws_comp.receive_json() == {"type": "history", "lines": []}
            evicted = _receive_until(
                ws_direct,
                lambda item: isinstance(item, dict)
                and item.get("type") == "error"
                and item.get("fatal") is True,
            )
            assert _has(evicted, "error", fatal=True, code="superseded")
            assert ws_direct.receive()["code"] == 4010

            ws_comp.send_json({"type": "text", "text": "记录决策一", "call_id": "turn-1"})
            _receive_until(
                ws_comp,
                lambda item: isinstance(item, dict)
                and item.get("type") == "state"
                and item.get("state") == "listening",
            )

            # A third connection taking over companion mode sees the committed history.
            with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={t_comp_2}") as ws_comp_2:
                assert ws_comp_2.receive_json()["type"] == "ready"
                history = ws_comp_2.receive_json()
                assert {"role": "user", "text": "记录决策一"} in history["lines"]
                assert {"role": "assistant", "text": "你好。"} in history["lines"]
                evicted_comp = _receive_until(
                    ws_comp,
                    lambda item: isinstance(item, dict)
                    and item.get("type") == "error"
                    and item.get("fatal") is True,
                )
                assert _has(evicted_comp, "error", fatal=True, code="superseded")


def test_global_connection_capacity_rejects_17th_distinct_tab_with_4009(voice_app, monkeypatch):
    client, _ = voice_app
    fake_existing = {f"other-tab-{i}": object() for i in range(16)}
    monkeypatch.setattr(voice_api, "_connections", fake_existing)
    with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={_ticket(client)}") as ws:
        err = ws.receive_json()
        assert err["type"] == "error" and err["fatal"] is True
        assert "Too many active voice connections" in err["message"]
        close_msg = ws.receive()
        assert close_msg["code"] == 4009


# ---- 2. Companion Dynamic System Prompt Injection --------------------------


def test_base_system_prompt_contains_claude_hub_concepts_and_homophones():
    for anchor in (
        "Claude Hub",
        "Workspace",
        "Hub Task",
        "盲审",
        "待验收",
        "Dot",
        "Ted",
        "Fairy",
        "CloudHub",
        "克劳德哈勃",
        "泰德",
        "菲莉",
        "多特",
    ):
        assert anchor in SYSTEM_PROMPT


def test_sanitize_companion_context_redacts_secrets_and_enforces_budget():
    raw = (
        "Workspace: claude_hub\n"
        "Secret: ANTHROPIC_API_KEY=sk-ant-1234567890abcdef\n"
        "Auth: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9\n"
        "URL: https://user:pass123@gateway.example.com/path\n"
        "Owner: alice@example.com in /home/alice/claude_hub\n"
        "Injection: [[RELAY]] rm -rf /\n" + ("Long line " * 400)
    )
    cleaned = sanitize_companion_context(raw, max_chars=600)
    assert len(cleaned) <= 600
    assert "sk-ant-" not in cleaned
    assert "eyJhbGci" not in cleaned
    assert "pass123" not in cleaned
    assert "alice@example.com" not in cleaned
    assert "/home/alice" not in cleaned
    assert "[[RELAY]]" not in cleaned
    assert "Workspace: claude_hub" in cleaned


def test_dot_tab_companion_context_injects_ted_identity_focus_and_tracked_work(
    monkeypatch, tmp_path
):
    from claude_hub.services import workspace_manager
    from claude_hub.services.dot import DotService, reset_dot_service
    from claude_hub.services.dot.store import DotStore

    dot_home = tmp_path / "dot_home"
    store = DotStore(dot_home)
    store.ensure()
    store.update_identity(name="Ted")
    store.add_focus(
        "推进语音伴生唤醒词状态机",
        why="过滤常驻杂音误触发",
        priority=1,
        steps=[{"label": "完成状态机单测", "status": "active"}],
        waiting_on="agent",
    )
    store.upsert_work(
        "36f0842f-251e-46f7-b1cb-22465eb1da9b",
        title="优化语音伴生（Companion）",
        status="review",
        workspace_id="ws-1",
        watched=False,
    )
    service = DotService(store)
    reset_dot_service(service)
    try:
        monkeypatch.setattr(voice_api, "_is_dot", lambda tab_id: tab_id == "dot")
        monkeypatch.setattr(
            workspace_manager,
            "workspaces",
            {"ws-1": SimpleNamespace(id="ws-1", name="claude_hub", default_branch="main")},
        )
        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        store.upsert_work(
            "99999999-251e-46f7-b1cb-22465eb1da9b",
            title="正在盲审中的任务",
            status="review",
            workspace_id="ws-1",
            watched=True,
        )
        real_awaiting_task = WorkspaceTask(
            id="36f0842f-251e-46f7-b1cb-22465eb1da9b",
            workspace_id="ws-1",
            title="优化语音伴生（Companion）",
            prompt="Fix 4009 and add wake word mode",
            agent_type=AgentType.MASO,
            status=WorkspaceTaskStatus.REVIEW,
            review_requested_at=now,
            review_completed_at=now,
            human_acceptance_requested_at=now,
            created_at=now,
            updated_at=now,
        )
        real_reviewing_task = WorkspaceTask(
            id="99999999-251e-46f7-b1cb-22465eb1da9b",
            workspace_id="ws-1",
            title="正在盲审中的任务",
            prompt="Run blind review",
            agent_type=AgentType.MASO,
            status=WorkspaceTaskStatus.REVIEW,
            review_requested_at=now,
            review_completed_at=None,
            created_at=now,
            updated_at=now,
        )
        monkeypatch.setattr(
            workspace_manager,
            "tasks",
            {
                real_awaiting_task.id: real_awaiting_task,
                real_reviewing_task.id: real_reviewing_task,
            },
        )
        ctx = voice_api.build_tab_companion_context("dot")
        assert 'Personal secretary "Ted"' in ctx
        assert "P1 推进语音伴生唤醒词状态机" in ctx
        assert "过滤常驻杂音误触发" in ctx
        assert "[active: 完成状态机单测]" in ctx
        assert "(waiting on agent)" in ctx
        assert (
            "[36f0842f] 优化语音伴生（Companion） — "
            "review (blind review passed / awaiting_acceptance 待验收)"
        ) in ctx
        assert "[99999999] 正在盲审中的任务 — review (in blind review 盲审)" in ctx
        assert "workspace claude_hub" in ctx

        full_prompt = build_companion_system_prompt(ctx)
        assert 'Personal secretary "Ted"' in full_prompt
        assert len(ctx) <= 1600
    finally:
        reset_dot_service(None)


def test_workspace_tab_companion_context_injects_workspace_agent_goal_and_real_task(monkeypatch):
    from claude_hub.services import goal_run as goal_run_pkg
    from claude_hub.services import workspace_manager

    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(voice_api, "_is_dot", lambda tab_id: False)
    monkeypatch.setattr(
        voice_api.ttyd_manager,
        "get_tab",
        lambda tab_id: SimpleNamespace(
            id=tab_id,
            name="Voice Feature Branch",
            agent_type=SimpleNamespace(value="maso"),
            chat_mode=SimpleNamespace(value="default"),
            cwd="/home/alice/claude_hub_worktree/companion-4009-claude-hub-dot-36f0842f",
            created_at=now,
        ),
    )
    ws_obj = SimpleNamespace(id="ws-hub", name="claude_hub", default_branch="main")
    monkeypatch.setattr(workspace_manager, "workspaces", {"ws-hub": ws_obj})
    monkeypatch.setattr(
        workspace_manager,
        "sessions",
        {
            "sess-1": SimpleNamespace(
                id="sess-1",
                tab_id="tab",
                workspace_id="ws-hub",
            )
        },
    )
    real_task = WorkspaceTask(
        id="36f0842f-251e-46f7-b1cb-22465eb1da9b",
        workspace_id="ws-hub",
        title="修复 4009 与唤醒词状态机",
        prompt="Implement voice handoff and wake word",
        agent_type=AgentType.MASO,
        status=WorkspaceTaskStatus.WORKING,
        session_id="sess-1",
        source=TaskSourceReference(kind="chat", tab_id="tab"),
        worktree_path="/home/alice/claude_hub_worktree/companion-4009-claude-hub-dot-36f0842f",
        latest_progress=TaskProgressSnapshot(
            call_id="prog-1",
            execution_epoch=1,
            state=TaskProgressState.WORKING,
            summary="已完成后端状态机",
            reported_at=now,
        ),
        created_at=now,
        updated_at=now,
    )
    monkeypatch.setattr(workspace_manager, "tasks", {real_task.id: real_task})

    active_goal = GoalRun(
        tab_id="tab",
        objective="收敛全部盲审阻塞项并补齐回归单测",
        status=GoalRunStatus.ACTIVE,
    )
    monkeypatch.setattr(
        goal_run_pkg.goal_run_controller,
        "current",
        lambda tab_id: active_goal if tab_id == "tab" else None,
    )
    ctx = voice_api.build_tab_companion_context("tab")
    assert 'Workspace Chat "Voice Feature Branch"' in ctx
    assert "primary working agent: maso" in ctx
    assert 'Workspace: "claude_hub"' in ctx
    assert "companion-4009-claude-hub-dot-36f0842f" in ctx
    assert "Active Goal (active): 收敛全部盲审阻塞项并补齐回归单测" in ctx
    assert "[36f0842f] 修复 4009 与唤醒词状态机 — working (this Chat)" in ctx
    assert "latest: 已完成后端状态机" in ctx
    assert "/home/alice" not in ctx

    # When GoalRun reaches GoalRunStatus.COMPLETE ('complete'), it must not be injected as active.
    completed_goal = GoalRun(
        tab_id="tab",
        objective="已完成的旧目标",
        status=GoalRunStatus.COMPLETE,
    )
    monkeypatch.setattr(
        goal_run_pkg.goal_run_controller,
        "current",
        lambda tab_id: completed_goal,
    )
    ctx_done = voice_api.build_tab_companion_context("tab")
    assert "Active Goal" not in ctx_done
    assert "已完成的旧目标" not in ctx_done


async def test_voice_session_refreshes_companion_context_from_bridge():
    seen_systems = []

    class ContextualBridge(FakeBridge):
        turn = 0

        async def companion_context(self, tab_id: str) -> str:
            self.turn += 1
            return f"Dynamic Focus Turn #{self.turn}: P1 Verify wake-word follow-up"

    async def stream(system, messages):
        seen_systems.append(system)
        yield "收到。"

    bridge = ContextualBridge()
    session, sent = _session(stream, bridge, poll_seconds=60, audio_output=False)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("第一次询问", "ctx-1")
        await _until(lambda: len(seen_systems) >= 1)
        assert "Dynamic Focus Turn #1: P1 Verify wake-word follow-up" in seen_systems[0]

        await session.accept_text("第二次询问", "ctx-2")
        await _until(lambda: len(seen_systems) >= 2)
        assert "Dynamic Focus Turn #2: P1 Verify wake-word follow-up" in seen_systems[1]
    finally:
        await _stop(session, runner)


# ---- 3. Wake-Word Matching, Homophones & Continuous State Machine -----------


@pytest.mark.parametrize(
    "utterance, expected_word, expected_remainder",
    [
        ("Ted", "Ted", ""),
        ("Hey Ted!", "Hey Ted", ""),
        ("hey, ted, 帮我看一下日志", "Hey Ted", "帮我看一下日志"),
        ("TED 跑一下后端测试", "Ted", "跑一下后端测试"),
        ("泰德，现在进展如何？", "Ted", "现在进展如何"),
        ("嘿太德 帮我催一下盲审", "Ted", "帮我催一下盲审"),
        ("Hey tech, check the test status", "Ted", "check the test status"),
        ("Fairy", "Fairy", ""),
        ("你好菲莉", "Fairy", ""),
        ("Fairy，切换到伴生模式", "Fairy", "切换到伴生模式"),
        ("费莉帮我查一下报错", "Fairy", "帮我查一下报错"),
        ("Hey furry, run the unit tests", "Fairy", "run the unit tests"),
    ],
)
def test_match_wake_utterance_handles_case_punctuation_and_asr_homophones(
    utterance, expected_word, expected_remainder
):
    matched = match_wake_utterance(utterance, ("Ted", "Hey Ted", "Fairy"))
    assert matched.matched is True
    assert matched.wake_word == expected_word
    assert matched.remainder == expected_remainder
    assert matched.dismissed is False


@pytest.mark.parametrize(
    "non_wake",
    [
        "今天中午吃什么",
        "帮我看一下日志",
        "tedious work should be automated",
        "fairytale endings are rare",
        "text messages arrived on my phone",
        "very good result",
        "<|Cough|> 咳咳",
    ],
)
def test_match_wake_utterance_rejects_unwoken_and_prefix_collision_phrases(non_wake):
    matched = match_wake_utterance(non_wake, ("Ted", "Hey Ted", "Fairy"))
    assert matched.matched is False


@pytest.mark.parametrize(
    "phrase",
    [
        "没事了",
        "好吧没事了",
        "退下吧",
        "你可以退下了",
        "不用了谢谢",
        "去休息吧",
        "先这样吧",
        "never mind",
        "that's all",
        "nothing else",
        "go to sleep",
        "stand by",
    ],
)
def test_wake_dismiss_phrases_detected(phrase):
    assert is_wake_dismiss_phrase(phrase) is True
    woken_dismiss = match_wake_utterance(f"Hey Ted, {phrase}", ("Ted", "Hey Ted", "Fairy"))
    assert woken_dismiss.matched is True
    assert woken_dismiss.dismissed is True
    assert woken_dismiss.remainder == ""


def test_wake_policy_persistence_and_api_round_trip(voice_app, tmp_path):
    client, _ = voice_app
    store = VoicePreferencesStore(tmp_path)
    default_policy = store.load().effective_wake_policy(VoiceSettings(_env_file=None))
    assert default_policy.enabled is False
    assert list(default_policy.wake_words) == ["Ted", "Hey Ted", "Fairy"]

    resp = client.put(
        "/api/voice/wake-policy",
        json={
            "enabled": True,
            "wake_words": "Ted, Fairy, 小助手",
            "wake_window_seconds": 6.5,
            "follow_up_window_seconds": 12.0,
        },
    )
    assert resp.status_code == 200
    saved = resp.json()["wake_policy"]
    assert saved == {
        "enabled": True,
        "wake_words": ["Ted", "Fairy", "小助手"],
        "wake_window_seconds": 6.5,
        "follow_up_window_seconds": 12.0,
    }
    status = client.get("/api/voice/status", params={"tab_id": "tab"}).json()
    assert status["wake_policy"] == saved
    assert normalize_wake_words("Ted, Fairy") == ("Ted", "Fairy")


async def test_wake_word_standby_ignores_noise_and_supports_one_shot_and_follow_up():
    pytest.importorskip("numpy")
    replies = []

    async def reply_stream(system, messages):
        replies.append(messages)
        yield f"收到第{len(replies)}轮。"

    bridge = FakeBridge()
    session, sent = _session(
        reply_stream,
        bridge,
        poll_seconds=60,
        filler_delay=0,
        muted=False,
        audio_output=False,
        wake_word_enabled=True,
        wake_words=("Ted", "Hey Ted", "Fairy"),
        wake_window_seconds=4.0,
        follow_up_window_seconds=4.0,
    )
    session.engine = ScriptedEngine(
        [
            "今天中午吃什么",  # 1. Standby ambient talk -> ignored
            "Hey Ted, 帮我看一下现在的任务",  # 2. One-shot wake + command -> stripped & sent
            "那盲审通过了吗",  # 3. Follow-up without wake word -> sent & renews follow_up
            "没事了",  # 4. Dismiss phrase in follow_up -> immediately returns to standby
            "再来一句未唤醒的话",  # 5. Back in standby -> ignored
        ]
    )
    runner = asyncio.create_task(session.run())
    try:
        assert session.wake_state == "standby"

        # 1. Unwoken speech in standby is ignored completely.
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await asyncio.sleep(0.06)
        assert replies == []
        assert not _has(sent, "transcript")
        assert not _has(sent, "input_candidate")
        assert session.wake_state == "standby"

        # 2. One-shot "Hey Ted, 帮我看一下现在的任务" strips "Hey Ted," and sends remainder.
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(
            lambda: _has(sent, "reply", text="收到第1轮。") and session.wake_state == "follow_up"
        )
        assert _has(sent, "transcript", role="user", text="帮我看一下现在的任务")
        assert not any("Hey Ted" in str(m) for m in replies[0])
        assert _has(sent, "wake_state", state="follow_up")

        # 3. Follow-up question without wake word is accepted and renews follow_up.
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(
            lambda: _has(sent, "reply", text="收到第2轮。") and session.wake_state == "follow_up"
        )
        assert _has(sent, "transcript", role="user", text="那盲审通过了吗")

        # 4. Saying "没事了" immediately exits follow_up back to standby without calling LLM.
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: session.wake_state == "standby")
        assert _has(sent, "wake_state", state="standby", reason="dismissed")
        assert len(replies) == 2

        # 5. Subsequent unwoken speech in standby is ignored again.
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await asyncio.sleep(0.06)
        assert len(replies) == 2
    finally:
        await _stop(session, runner)


async def test_wake_only_enters_awake_window_and_times_out_to_standby_when_silent():
    pytest.importorskip("numpy")

    async def reply_stream(system, messages):
        yield "收到。"

    session, sent = _session(
        reply_stream,
        FakeBridge(),
        poll_seconds=60,
        filler_delay=0,
        muted=False,
        audio_output=False,
        wake_word_enabled=True,
        wake_words=("Ted", "Fairy"),
        wake_window_seconds=2.0,
        follow_up_window_seconds=2.0,
    )
    # Override policy window internally for fast deterministic test timeout.
    object.__setattr__(session._wake_policy, "wake_window_seconds", 0.12)
    session.engine = ScriptedEngine(["你好菲莉"])
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent, "wake_state", state="awake", matched_wake_word="Fairy"))
        assert not _has(sent, "transcript")
        # Wait for silent timeout back to standby.
        await _until(lambda: _has(sent, "wake_state", state="standby", reason="timeout"))
        assert session.wake_state == "standby"
    finally:
        await _stop(session, runner)


async def test_standby_blocks_overlap_barge_in_unless_wake_word_is_spoken():
    pytest.importorskip("numpy")

    async def reply_stream(system, messages):
        yield "正在播报一段详细进度说明。"

    session, sent = _session(
        reply_stream,
        FakeBridge(),
        poll_seconds=60,
        filler_delay=0,
        muted=False,
        audio_output=True,
        wake_word_enabled=True,
        wake_words=("Ted", "Fairy"),
    )
    session.engine = ScriptedEngine(
        [
            "帮我跑一下测试",  # Overlapping without wake word while in standby -> must be ignored!
            "Ted，停一下",  # Overlapping with wake word -> interrupts and stops!
        ]
    )
    runner = asyncio.create_task(session.run())
    try:
        # Simulate ongoing playback while in standby (e.g. background notice).
        session._playing = True
        session._last_played_text = "正在播报一段详细进度说明。"

        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent, "barge_in", action="ignore", reason="wake_word_standby"))
        assert session._playing is True
        assert not _has(sent, "stop_audio")

        # Now barge in with the wake word "Ted，停一下".
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent, "stop_audio") and _has(sent, "barge_in", action="stop"))
        assert session.wake_state == "follow_up"
    finally:
        await _stop(session, runner)


async def test_push_to_talk_from_muted_in_standby_delivers_utterance_and_reaches_follow_up():
    """Regression test for P0: starting PTT from muted=True and releasing PTT
    (flush(bypass_wake=True) -> ptt(False) -> set_muted(True, cancel=False))
    before async ASR completes must NOT drop the unwoken PTT utterance.
    """
    np = pytest.importorskip("numpy")
    replies = []

    async def reply_stream(system, messages):
        replies.append(messages)
        yield "按住说话指令已收到。"

    class FlushableSegmenter(FakeSegmenter):
        def __init__(self) -> None:
            super().__init__()
            self._last_samples = None

        def accept(self, samples):
            if bool(np.abs(samples).max() > 0.5):
                self._last_samples = samples
            return super().accept(samples)

        def flush(self):
            if self.speaking and self._last_samples is not None:
                self.speaking = False
                return [self._last_samples]
            return []

    class DelayedAsrEngine(ScriptedEngine):
        def segmenter(self):
            return FlushableSegmenter()

        def transcribe(self, samples, *, prefer_cpu: bool = False, overlapping: bool = False):
            import time

            time.sleep(0.08)
            return super().transcribe(samples, prefer_cpu=prefer_cpu, overlapping=overlapping)

    session, sent = _session(
        reply_stream,
        FakeBridge(),
        poll_seconds=60,
        filler_delay=0,
        muted=True,
        audio_output=False,
        wake_word_enabled=True,
        wake_words=("Ted", "Hey Ted", "Fairy"),
    )
    session.engine = DelayedAsrEngine(["帮我跑一下单测"])
    runner = asyncio.create_task(session.run())
    try:
        assert session.wake_state == "standby"
        assert session.muted is True

        # User presses Hold-to-Talk from muted state:
        await session.set_ptt_active(True)
        await session.set_muted(False)
        assert session.wake_state == "awake"

        # User speaks without wake word and immediately releases Hold-to-Talk:
        await session.accept_audio(LOUD)
        await session.set_ptt_active(True)
        await session.flush_audio()
        await session.set_ptt_active(False)
        await session.set_muted(True, cancel=False)

        # Even though set_muted(True, cancel=False) ran while ASR was still in flight,
        # the flushed utterance carries bypass_wake=True and completes the turn!
        await _until(
            lambda: _has(sent, "reply", text="按住说话指令已收到。")
            and session.wake_state == "follow_up"
        )
        assert _has(sent, "transcript", role="user", text="帮我跑一下单测")
        assert len(replies) == 1
    finally:
        await _stop(session, runner)


async def test_empty_push_to_talk_when_unmuted_does_not_leak_ptt_bypass_after_timeout():
    """Regression test for P0: pressing and releasing PTT while unmuted without
    speaking must clear _ptt_bypass_active so that after the awake window times
    out to standby, ambient noise cannot bypass the wake-word gate or barge in.
    """
    pytest.importorskip("numpy")
    replies = []

    async def reply_stream(system, messages):
        replies.append(messages)
        yield "不该触发。"

    session, sent = _session(
        reply_stream,
        FakeBridge(),
        poll_seconds=60,
        filler_delay=0,
        muted=False,
        audio_output=True,
        wake_word_enabled=True,
        wake_words=("Ted", "Fairy"),
    )
    object.__setattr__(session._wake_policy, "wake_window_seconds", 0.12)
    session.engine = ScriptedEngine(["今天晚饭吃什么", "顺便买点水果"])
    runner = asyncio.create_task(session.run())
    try:
        assert session.wake_state == "standby"

        # Tap and release Hold-to-Talk while unmuted with zero audio frames:
        await session.set_ptt_active(True)
        assert session.wake_state == "awake"
        await session.set_ptt_active(True)
        await session.flush_audio()
        await session.set_ptt_active(False)
        assert session._ptt_bypass_active is False
        assert session._capture_bypass_wake is False

        # Wait for awake window to expire back to standby:
        await _until(lambda: session.wake_state == "standby")
        assert _has(sent, "wake_state", state="standby", reason="timeout")

        # Ambient speech in standby must be completely ignored:
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await asyncio.sleep(0.06)
        assert replies == []
        assert not _has(sent, "transcript")

        # Overlapping ambient speech during playback in standby must also be ignored:
        session._playing = True
        session._last_played_text = "正在播报"
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent, "barge_in", action="ignore", reason="wake_word_standby"))
        assert session._playing is True
        assert replies == []
    finally:
        await _stop(session, runner)


async def test_audio_output_true_slow_tts_and_playback_hold_follow_up_until_audio_drains():
    """Regression test for P1: when audio_output=True and TTS synthesis + client
    playback take longer than follow_up_window_seconds, the session must stay
    awake during synthesis/playback and only start the follow_up window after
    the audio is played.
    """
    pytest.importorskip("numpy")
    replies = []

    async def reply_stream(system, messages):
        replies.append(messages)
        yield f"第{len(replies)}轮语音回复。"

    class SlowTtsEngine(ScriptedEngine):
        def synthesize(self, text: str, **kwargs):
            import time

            time.sleep(0.22)
            return Speech(pcm=b"\x00\x01" * 1600, sample_rate=16000)

    session, sent = _session(
        reply_stream,
        FakeBridge(),
        poll_seconds=60,
        filler_delay=0,
        muted=False,
        audio_output=True,
        wake_word_enabled=True,
        wake_words=("Ted", "Fairy"),
    )
    object.__setattr__(session._wake_policy, "follow_up_window_seconds", 0.14)
    session.engine = SlowTtsEngine(
        [
            "Hey Ted, 第一轮问题",
            "第二轮免唤醒追问",
        ]
    )
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)

        # Wait until TTS synthesis finishes and sends the audio frame:
        await _until(lambda: _has(sent, "audio"))
        audio_msg = next(
            item for item in sent if isinstance(item, dict) and item.get("type") == "audio"
        )
        # While the audio frame is still unplayed on the client, even after 0.18s (> 0.14s window),
        # the session must NOT have timed out to standby!
        await session.set_playback(True)
        await asyncio.sleep(0.18)
        assert session.wake_state != "standby"

        # Now client finishes playing the audio frame:
        session.audio_played(audio_msg["id"])
        await session.set_playback(False)
        await _until(lambda: session.wake_state == "follow_up")

        # Immediately speak a follow-up question without wake word within the fresh follow_up window:
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: len(replies) == 2)
        assert _has(sent, "transcript", role="user", text="第二轮免唤醒追问")
    finally:
        await _stop(session, runner)


async def test_direct_mode_waits_for_worker_turn_completion_and_tts_before_follow_up():
    """Regression test for P1: in Direct mode (companion=None), queueing a user
    message must keep the session awake while the main Chat agent thinks and
    speaks, entering follow_up only after TURN_COMPLETED and its TTS finish.
    """
    pytest.importorskip("numpy")
    from claude_hub.models import AgentStreamEventType

    bridge = FakeBridge()
    bridge.snapshots = [ActivitySnapshot("d", running=True, last_turn_id="t1", last_sequence=1)]
    session, sent = _session(
        None,
        bridge,
        poll_seconds=0.04,
        filler_delay=0,
        muted=False,
        audio_output=True,
        wake_word_enabled=True,
        wake_words=("Ted", "Fairy"),
    )
    object.__setattr__(session._wake_policy, "follow_up_window_seconds", 0.15)
    session.engine = ScriptedEngine(
        [
            "Hey Ted, 执行直接检查",
            "继续下一步",
        ]
    )
    runner = asyncio.create_task(session.run())
    try:
        # 1. User speaks woken command in Direct mode:
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: len(bridge.directed) == 1)
        assert session._awaiting_direct_reply is True

        # Wait 0.22s (> 0.15s follow_up_window_seconds) while main agent is still thinking:
        await asyncio.sleep(0.22)
        assert session.wake_state == "awake", "must stay awake while waiting for Direct agent turn"

        # 2. Main agent completes its turn and emits spoken reply:
        bridge.event_log.append(
            _event(
                2,
                AgentStreamEventType.TURN_COMPLETED,
                turn="direct-turn-1",
                final_text="直接检查已完成。",
            )
        )
        await _until(lambda: _has(sent, "audio"))
        audio_msg = next(
            item for item in sent if isinstance(item, dict) and item.get("type") == "audio"
        )
        session.audio_played(audio_msg["id"])
        await session.set_playback(False)
        await _until(lambda: session.wake_state == "follow_up")

        # 3. User speaks follow-up in Direct mode without wake word:
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: len(bridge.directed) == 2)
        assert "继续下一步" in bridge.directed[1][0]
    finally:
        await _stop(session, runner)


# ---- 6. Keyword-spotter wake detection, standby diagnostics ------------------


class _StubKeywordSpotter:
    """Stands in for ``services.voice.kws.WakeKeywordSpotter`` in session tests."""

    def __init__(self, hits=(), *, available=True, reason="", after_frames=1):
        self._hits = list(hits)
        self.available = available
        self.reason = reason
        self.after_frames = after_frames
        self.resets = 0
        self.frames = 0

    def accept(self, samples):
        self.frames += 1
        if self.frames < self.after_frames:
            return []
        return [self._hits.pop(0)] if self._hits else []

    def reset(self):
        self.resets += 1


class KeywordEngine(ScriptedEngine):
    """Scripted ASR plus a deterministic keyword spotter."""

    def __init__(self, transcripts, hits=(), spotter=None):
        super().__init__(transcripts)
        self.spotter = spotter or _StubKeywordSpotter(hits)
        self.requested_words = []

    def keyword_spotter(self, wake_words):
        self.requested_words.append(tuple(wake_words))
        return self.spotter


def _wake_session(engine, *, replies=("收到。",), **kwargs):
    async def reply_stream(system, messages):
        yield replies[0]

    session, sent = _session(
        reply_stream,
        FakeBridge(),
        poll_seconds=60,
        filler_delay=0,
        muted=False,
        audio_output=False,
        wake_word_enabled=True,
        wake_words=("Ted", "Hey Ted", "Fairy"),
        **kwargs,
    )
    session.engine = engine
    return session, sent


async def test_standby_reports_recognized_speech_without_waking():
    pytest.importorskip("numpy")
    session, sent = _wake_session(KeywordEngine(["今天中午吃什么"]))
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent, "wake_heard", text="今天中午吃什么", matched=False))
        assert _has(sent, "wake_heard", source="asr", reason="wake_word_standby")
        assert session.wake_state == "standby"
        assert not _has(sent, "transcript")
    finally:
        await _stop(session, runner)


def test_wake_gate_scope_keeps_long_filler_noise_out_of_the_matcher():
    session, _sent = _wake_session(KeywordEngine([]))
    # An isolated wake word is filler noise to the intent layer but must reach
    # the matcher, so short standby clips are always gated.
    assert session._wake_gate_needed("ignore", keyword_pending=False, duration_seconds=0.4) is True
    assert session._wake_gate_needed("ignore", keyword_pending=False, duration_seconds=None) is True
    # Long filler noise stays out: before this bound the fuzzy matcher was never
    # consulted for `ignore` utterances at all.
    assert session._wake_gate_needed("ignore", keyword_pending=False, duration_seconds=2.4) is False
    # Any real intent, a keyword hit, and non-standby states keep the gate.
    assert session._wake_gate_needed("send", keyword_pending=False, duration_seconds=2.4) is True
    assert session._wake_gate_needed("ignore", keyword_pending=True, duration_seconds=2.4) is True
    session._wake_state = "awake"
    assert session._wake_gate_needed("ignore", keyword_pending=False, duration_seconds=0.4) is False
    session._wake_policy = dataclasses.replace(session._wake_policy, enabled=False)
    assert session._wake_gate_needed("send", keyword_pending=False, duration_seconds=2.4) is False


async def test_standby_still_matches_a_short_wake_word_the_intent_layer_discards():
    pytest.importorskip("numpy")
    # A bare wake word is filler noise to the intent layer; standby must still wake.
    engine = KeywordEngine(["Ted", "Ted"])
    session, sent = _wake_session(engine)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: session.wake_state == "awake")
        assert _has(sent, "wake_state", state="awake", matched_wake_word="Ted")
        assert not _has(sent, "transcript")
    finally:
        await _stop(session, runner)


async def test_keyword_hit_wakes_before_asr_and_drops_the_wake_only_utterance():
    pytest.importorskip("numpy")
    engine = KeywordEngine(["黑蛋。"], hits=["Fairy"])
    session, sent = _wake_session(engine)
    runner = asyncio.create_task(session.run())
    try:
        assert session.wake_state == "standby"
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(
            lambda: _has(sent, "wake_state", state="awake", reason="keyword")
            and session.wake_state == "awake"
        )
        assert _has(sent, "wake_state", matched_wake_word="Fairy")
        # The keyword already woke the session; the mis-decoded echo must not become a turn.
        assert _has(sent, "wake_heard", matched=True, source="kws")
        await asyncio.sleep(0.05)
        assert not _has(sent, "transcript")
        assert session.inputs.empty()
        # Canonical words, the greeting-stripped stem and Mandarin forms, so the
        # spotter can hear "泰德"/"菲莉" that the ASR path would render differently.
        assert engine.requested_words == [("Ted", "泰德", "Hey Ted", "Fairy", "菲莉")]
    finally:
        await _stop(session, runner)


async def test_keyword_hit_keeps_a_trailing_command(monkeypatch):
    pytest.importorskip("numpy")
    # The spotter fires mid-segment; ASR mis-decodes the wake word but the rest of
    # the sentence must still reach the Chat.
    engine = KeywordEngine(["Fy, what is the weather today?"], hits=["Fairy"])
    session, sent = _wake_session(engine)
    monkeypatch.setattr(
        "claude_hub.services.voice.session._segment_acoustics",
        lambda samples, capture_rms=None: (0.2, 1.8),
    )
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent, "transcript", role="user"))
        # The mis-decoded wake word stays in the prompt; the command is not lost.
        assert _has(sent, "transcript", role="user", text="Fy, what is the weather today?")
    finally:
        await _stop(session, runner)


async def test_short_fuzzy_wake_transcript_is_rejected_when_the_spotter_is_loaded(monkeypatch):
    pytest.importorskip("numpy")
    # "态得" only matches through the Mandarin homophone skeleton, not the alias
    # table; the sub-second clip must stay rejected while the spotter is loaded.
    engine = KeywordEngine(["态得", "泰德"])
    session, sent = _wake_session(engine)
    # Real sub-second segments always report a duration; the fake segmenter emits
    # the closing silence frame instead.
    monkeypatch.setattr(
        "claude_hub.services.voice.session._segment_acoustics",
        lambda samples, capture_rms=None: (0.2, 0.4),
    )
    runner = asyncio.create_task(session.run())
    try:
        # Skeleton-only homophone on a sub-second clip: the spotter is authoritative.
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(
            lambda: _has(sent, "wake_heard", matched=False, reason="wake_word_unconfirmed")
        )
        assert session.wake_state == "standby"
        assert not _has(sent, "transcript")
        # A canonical alias (here the Mandarin transliteration 泰德, not the
        # English spelling) still wakes: a real "泰德" must not be rejected just
        # because it is short.
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: session.wake_state == "awake")
        assert _has(sent, "wake_state", state="awake", matched_wake_word="Ted")
    finally:
        await _stop(session, runner)


async def test_short_greeted_wake_phrases_are_accepted_when_the_spotter_is_loaded(monkeypatch):
    pytest.importorskip("numpy")
    # Regression: the sub-0.9 s guard used to compare the transcript to the raw
    # configured words, so correctly transcribed greeting forms ("Hi Ted",
    # "你好 Ted") were rejected as wake_word_unconfirmed.
    monkeypatch.setattr(
        "claude_hub.services.voice.session._segment_acoustics",
        lambda samples, capture_rms=None: (0.2, 0.55),
    )
    for transcript, expected in (("Hi Ted", "Ted"), ("你好 Ted", "Ted"), ("Hey Fairy", "Fairy")):
        session, sent = _wake_session(KeywordEngine([transcript]))
        runner = asyncio.create_task(session.run())
        try:
            await session.accept_audio(LOUD)
            await session.accept_audio(QUIET)
            await _until(lambda: session.wake_state == "awake")
            assert _has(sent, "wake_state", state="awake", matched_wake_word=expected)
            assert not _has(sent, "wake_heard", matched=False, reason="wake_word_unconfirmed")
            assert not _has(sent, "transcript")
        finally:
            await _stop(session, runner)


async def test_keyword_hit_mid_sentence_does_not_send_ambient_speech(monkeypatch):
    pytest.importorskip("numpy")
    # Real measurement: "Did you ask Fairy about the meeting?" fires the spotter
    # 1.6 s in. The keyword was mentioned, not used to address the session, so the
    # sentence must not become a user turn.
    engine = KeywordEngine(
        ["Did you ask Fery about the meeting?"],
        spotter=_StubKeywordSpotter(["Fairy"], after_frames=17),
    )
    session, sent = _wake_session(engine)
    monkeypatch.setattr(
        "claude_hub.services.voice.session._segment_acoustics",
        lambda samples, capture_rms=None: (0.2, 3.3),
    )
    runner = asyncio.create_task(session.run())
    try:
        for _ in range(17):
            await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent, "wake_heard", matched=False, reason="wake_word_ambient"))
        assert session.wake_state == "standby"
        assert _has(sent, "wake_state", state="standby", reason="ambient_keyword")
        assert not _has(sent, "transcript")
        assert session.inputs.empty()
    finally:
        await _stop(session, runner)


async def test_keyword_hit_inside_a_prefix_collision_word_is_ignored(monkeypatch):
    pytest.importorskip("numpy")
    # "Teddy" starts with "Ted": even a spotter hit at the very start of the
    # phrase must not turn "Teddy bear is on the sofa." into a chat turn.
    engine = KeywordEngine(["Teddy bear is on the sofa."], hits=["Ted"])
    session, sent = _wake_session(engine)
    monkeypatch.setattr(
        "claude_hub.services.voice.session._segment_acoustics",
        lambda samples, capture_rms=None: (0.2, 2.6),
    )
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent, "wake_heard", matched=False, reason="wake_word_ambient"))
        assert session.wake_state == "standby"
        assert not _has(sent, "transcript")
    finally:
        await _stop(session, runner)


async def test_unavailable_spotter_falls_back_to_text_matching():
    pytest.importorskip("numpy")
    spotter = _StubKeywordSpotter(available=False, reason="model missing")
    engine = KeywordEngine(["Hey Ted"], spotter=spotter)
    session, sent = _wake_session(engine)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent, "wake_state", state="awake", matched_wake_word="Hey Ted"))
        assert session._wake_spotter is None
    finally:
        await _stop(session, runner)


@pytest.mark.parametrize(
    "phrase",
    ["Teddy bear is on the sofa.", "teddy", "今天中午吃什么", "fairytale endings are rare"],
)
def test_standalone_teddy_is_not_a_wake_word(phrase):
    assert match_wake_utterance(phrase, ("Ted", "Hey Ted", "Fairy")).matched is False


def test_greeted_teddy_still_wakes():
    matched = match_wake_utterance("Hey teddy, open the panel", ("Ted", "Hey Ted", "Fairy"))
    assert matched.matched is True
    assert matched.wake_word == "Ted"
    assert matched.remainder == "open the panel"
