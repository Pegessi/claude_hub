"""Unit and session integration tests for two-stage barge-in intent recognition."""

from __future__ import annotations

import asyncio
import json
import struct

import httpx
import pytest

from claude_hub.api import voice as voice_api
from claude_hub.services.voice import LLMEndpoint, Speech, VoiceLLMError
from claude_hub.services.voice.intent import (
    BARGE_IN_SYSTEM_PROMPT,
    classify_barge_in,
    decide_utterance,
    is_incomplete_utterance,
    join_spoken_clauses,
    make_llm_barge_in_classifier,
)
from tests.test_voice_mode import (
    FakeBridge,
    FakeEngine,
    _event,
    _has,
    _receive_until,
    _session,
    _stop,
    _ticket,
    _until,
    voice_app,
)

LOUD = struct.pack("<h", 30000) * 1600
QUIET = b"\x00\x00" * 1600
SPOKEN = "后端的全部测试已经通过，前端还有两个单元测试失败，原因是快照过期。"


class ScriptedEngine(FakeEngine):
    def __init__(self, transcripts):
        self._items = list(transcripts) if isinstance(transcripts, (list, tuple)) else [transcripts]
        self.calls = 0

    def transcribe(self, samples, *, prefer_cpu=False, overlapping=False):
        idx = min(self.calls, len(self._items) - 1)
        self.calls += 1
        return self._items[idx]


def _sse(*items: dict) -> str:
    return "".join(f"data: {json.dumps(item)}\n\n" for item in items) + "data: [DONE]\n\n"


# ---- Stage 1: Noise, filler, hallucination & echo rejection ----------------


@pytest.mark.parametrize(
    "text",
    [
        "<|Cough|>",
        "<|Laughter|>",
        "<|Applause|>",
        "<|BGM|>",
        "<|Noise|>",
        "<|Cry|>",
        "<|Sneeze|>",
        "<|Breath|>",
        "<|Cough|> 咳咳",
        "[音乐]",
        "(笑)",
        "（咳嗽）",
        "♪ la la ♪",
    ],
)
def test_stage1_rejects_sensevoice_and_bracketed_nonspeech_events(text):
    decision = decide_utterance(text, overlapping=True, spoken_text=SPOKEN)
    assert decision.action == "ignore"
    assert decision.reason == "non_speech_event"


@pytest.mark.parametrize(
    "text",
    [
        "字幕",
        "谢谢观看",
        "感谢观看",
        "感谢收看",
        "请不吝点赞订阅",
        "字幕由amara.org社区提供",
        "优优独播剧场",
        "Thank you for watching.",
        "Thanks for watching!",
        "Subtitles by",
    ],
)
def test_stage1_rejects_asr_silence_hallucinations(text):
    for overlapping in (True, False):
        decision = decide_utterance(text, overlapping=overlapping, spoken_text=SPOKEN)
        assert decision.action == "ignore"
        assert decision.reason == "asr_hallucination"


def test_stage1_you_hallucination_only_blocked_on_tiny_overlap_or_background():
    assert decide_utterance("you", overlapping=True, duration_seconds=0.30).action == "ignore"
    assert (
        decide_utterance("you", overlapping=True, duration_seconds=0.30).reason
        == "asr_hallucination"
    )
    assert decide_utterance("you", overlapping=True, background=True).action == "ignore"
    normal = decide_utterance("you can run the backend tests now", overlapping=False)
    assert normal.action == "send"


@pytest.mark.parametrize(
    "filler",
    [
        "嗯",
        "嗯嗯",
        "啊",
        "哦",
        "噢",
        "呃",
        "额",
        "哈",
        "咳",
        "唔",
        "um",
        "uh",
        "uhh",
        "umm",
        "ah",
        "oh",
        "hm",
        "hmm",
        "mhm",
        "uh-huh",
        "yeah",
        "yep",
        "mm",
    ],
)
def test_stage1_ignores_listener_backchannels_during_playback(filler):
    decision = decide_utterance(filler, overlapping=True, spoken_text=SPOKEN)
    assert decision.action == "ignore"
    assert decision.reason == "backchannel_or_filler"


def test_stage1_ignores_low_energy_short_fragments_only_when_quiet():
    quiet = decide_utterance("好", overlapping=True, spoken_text="要继续吗？", speech_rms=0.006)
    assert quiet.action == "ignore" and quiet.reason == "low_energy_noise"
    normal = decide_utterance("好", overlapping=True, spoken_text="要继续吗？", speech_rms=0.12)
    assert normal.action == "confirm"


@pytest.mark.parametrize(
    "heard, spoken",
    [
        ("快兆过期", "原因是快照过期，建议先更新快照"),
        ("快兆过漆", "原因是快照过期"),
        ("主分枝", "然后再决定要不要合并到主分支"),
        ("把测式用力跑通", "我已经把测试用例跑通了"),
    ],
)
def test_stage1_catches_cjk_homophone_playback_echo(heard, spoken):
    decision = decide_utterance(heard, overlapping=True, spoken_text=spoken)
    assert decision.action == "ignore"
    assert decision.reason == "echo"


def test_stage1_does_not_mistake_short_contradiction_for_echo():
    decision = decide_utterance("没通过", overlapping=True, spoken_text="后端测试已经通过")
    assert decision.action != "ignore"


# ---- Stage 1: Stop commands vs active barge-in instructions ----------------


@pytest.mark.parametrize(
    "phrase",
    [
        "停",
        "停一下",
        "先停一下",
        "好先停一下",
        "行了别说了",
        "别说了",
        "不用说了",
        "打住",
        "够了",
        "可以了不用念了",
        "别念了",
        "安静",
        "闭嘴",
        "stop",
        "stop speaking",
        "stop please",
        "okay stop",
        "hold on",
        "pause",
        "quiet",
        "shut up",
        "enough",
    ],
)
def test_stage1_pure_stop_phrases_during_playback(phrase):
    decision = decide_utterance(phrase, overlapping=True, spoken_text=SPOKEN)
    assert decision.action == "stop"
    assert decision.reason == "explicit_stop"


@pytest.mark.parametrize(
    "utterance, expected_reason",
    [
        ("助手帮我跑一下测试", "wake_address"),
        ("Fairy，换个音色", "wake_address"),
        ("Fairy帮我看下", "wake_address"),
        ("Claude，先检查后端", "wake_address"),
        ("Agent帮我看下日志", "wake_address"),
        ("Hey assistant, run the tests", "wake_address"),
        ("Assistant, switch to CPU", "wake_address"),
        ("停一下，先看后端日志", "stop_and_redirect"),
        ("停一下，帮我把后端测试跑了", "stop_and_redirect"),
        ("等一下，换成 Super Relay 模型", "stop_and_redirect"),
        ("别说了，直接看报错日志", "stop_and_redirect"),
        ("不对，换成 Super Relay", "stop_and_redirect"),
        ("不对，应该改 session.py", "stop_and_redirect"),
        ("等等，先看第二个问题", "stop_and_redirect"),
        ("stop, switch to companion mode", "stop_and_redirect"),
        ("帮我跑一下测试", "task_directed"),
        ("直接帮我跑一下测试", "task_directed"),
        ("请帮我检查一下配置", "task_directed"),
        ("你帮我看下这个报错", "task_directed"),
        ("你看看后端日志", "task_directed"),
        ("你看下为什么挂了", "task_directed"),
        ("麻烦你重跑一下单测", "task_directed"),
        ("把模型改成 Super Relay", "task_directed"),
        ("换成伴生模式", "task_directed"),
        ("切到 CPU 模式", "task_directed"),
        ("改成用本地模型", "task_directed"),
        ("为什么前端会挂？", "task_directed"),
        ("怎么会超时呢？", "task_directed"),
        ("能不能换个伴生模型？", "task_directed"),
        ("可不可以先跑后端？", "task_directed"),
        ("can you run pytest now", "task_directed"),
        ("could you check session.py", "task_directed"),
        ("please check the backend logs", "task_directed"),
        ("switch to companion mode", "task_directed"),
        ("change the model to haiku", "task_directed"),
    ],
)
def test_stage1_active_barge_in_sends_immediately(utterance, expected_reason):
    decision = decide_utterance(utterance, overlapping=True, spoken_text=SPOKEN)
    assert decision.action == "send"
    assert decision.reason == expected_reason
    assert decision.text == utterance


def test_stage1_background_attenuation_guard_blocks_send_and_stop():
    short_stop = decide_utterance("停一下", overlapping=True, background=True)
    assert short_stop.action == "ignore"
    assert short_stop.reason == "background_noise"

    for cmd in ("帮我跑一下测试", "助手，帮我看下日志", "停一下，先看后端日志"):
        guarded = decide_utterance(cmd, overlapping=True, background=True)
        assert guarded.action == "confirm"
        assert guarded.reason == "background_attenuated"


# ---- Stage 2: Low-latency LLM barge-in classifier --------------------------


def test_barge_in_system_prompt_stays_compact():
    # Rough token upper bound: < 180 tokens so prefill latency is negligible.
    assert len(BARGE_IN_SYSTEM_PROMPT.split()) < 120


@pytest.mark.parametrize(
    "label, expected",
    [
        ("INTERRUPT", "send"),
        ("STOP", "stop"),
        ("IGNORE", "ignore"),
        ("CONFIRM", "confirm"),
        ("unknown output", "confirm"),
    ],
)
async def test_llm_classifier_anthropic_disables_thinking_and_maps_labels(label, expected):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        body = _sse(
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": label}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)

    endpoint = LLMEndpoint("anthropic", "https://llm.example", "key", "haiku", "test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        classifier = make_llm_barge_in_classifier(endpoint, client=client, timeout=0.6)
        result = await classifier("今天中午吃什么", SPOKEN)
    assert result == expected
    assert captured["body"]["max_tokens"] == 16
    assert captured["body"]["thinking"] == {"type": "disabled"}


async def test_llm_classifier_openai_sets_reasoning_none_and_retries_on_400():
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(400, text="reasoning_effort unsupported")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=_sse({"choices": [{"delta": {"content": "IGNORE"}, "finish_reason": "stop"}]}),
        )

    endpoint = LLMEndpoint("openai", "http://llm.local/v1", "tok", "fast-model", "test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        classifier = make_llm_barge_in_classifier(endpoint, client=client, timeout=0.6)
        first = await classifier("快递放门口就行", SPOKEN)
        second = await classifier("今天中午吃什么", SPOKEN)
    assert first == "ignore" and second == "ignore"
    assert len(bodies) == 3
    assert bodies[0]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in bodies[1]
    assert "reasoning_effort" not in bodies[2]


async def test_llm_classifier_timeout_and_http_errors_fallback_to_confirm():
    async def slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(2.0)
        return httpx.Response(200, text="INTERRUPT")

    endpoint = LLMEndpoint("anthropic", "https://llm.example", "key", "haiku", "test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(slow_handler)) as client:
        result = await classify_barge_in(
            "那前端快照更完了吗", SPOKEN, endpoint, client=client, timeout=0.05
        )
    assert result == "confirm"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(503, text="unavailable"))
    ) as client:
        err_result = await classify_barge_in(
            "那前端快照更完了吗", SPOKEN, endpoint, client=client, timeout=0.3
        )
    assert err_result == "confirm"


# ---- Stage 2: VoiceSession & WebSocket integration -------------------------


async def _playing_session(recognized: str, *, classifier=None):
    pytest.importorskip("numpy")
    bridge = FakeBridge()
    bridge.event_log = [_event(0, "turn_completed", final_text=SPOKEN)]
    session, sent = _session(
        None,
        bridge,
        poll_seconds=0.01,
        initial_cursor=-1,
        intent_classifier=classifier,
    )
    session.engine = ScriptedEngine(recognized)
    runner = asyncio.create_task(session.run())
    try:
        await _until(lambda: _has(sent, "audio"))
        await session.set_playback(True)
    except BaseException:
        await _stop(session, runner)
        raise
    return session, bridge, sent, runner


async def test_session_stage2_interrupt_actively_interrupts_and_delivers():
    seen_calls = []

    async def classifier(utterance: str, spoken_text: str):
        seen_calls.append((utterance, spoken_text))
        return "send"

    text = "那前端的快照更完了吗"
    session, bridge, sent, runner = await _playing_session(text, classifier=classifier)
    try:
        boundary = len(sent)
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent[boundary:], "delivery", state="queued"))
        assert seen_calls and seen_calls[0][0] == text
        assert "快照过期" in seen_calls[0][1]
        assert _has(sent[boundary:], "stop_audio")
        assert _has(sent[boundary:], "barge_in", action="send", reason="llm_send")
        assert _has(sent[boundary:], "transcript", text=text)
        assert not _has(sent[boundary:], "input_candidate")
        assert len(bridge.directed) == 1
    finally:
        await _stop(session, runner)


async def test_session_stage2_ignore_preserves_playback_without_candidate_and_emits_barge_in():
    async def classifier(utterance: str, spoken_text: str):
        return "ignore"

    session, bridge, sent, runner = await _playing_session("快递放门口就行", classifier=classifier)
    try:
        boundary = len(sent)
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(
            lambda: _has(sent[boundary:], "barge_in", action="ignore", reason="llm_ignore")
        )
        assert not _has(sent[boundary:], "stop_audio")
        assert not _has(sent[boundary:], "input_candidate")
        assert not _has(sent[boundary:], "transcript")
        assert bridge.directed == []
    finally:
        await _stop(session, runner)


async def test_session_stage2_error_falls_back_safely_to_input_candidate():
    async def broken_classifier(utterance: str, spoken_text: str):
        raise RuntimeError("classifier timeout")

    text = "用刚说的那个新模型吧"
    session, bridge, sent, runner = await _playing_session(text, classifier=broken_classifier)
    try:
        boundary = len(sent)
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent[boundary:], "input_candidate", text=text))
        assert not _has(sent[boundary:], "stop_audio")
        assert not _has(sent[boundary:], "error")
        assert bridge.directed == []
    finally:
        await _stop(session, runner)


async def test_session_stage2_stop_halts_playback_without_worker_delivery():
    async def stop_classifier(utterance: str, spoken_text: str):
        return "stop"

    session, bridge, sent, runner = await _playing_session(
        "我先自己看一眼", classifier=stop_classifier
    )
    try:
        boundary = len(sent)
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: _has(sent[boundary:], "reply", text="已停止播报。"))
        assert _has(sent[boundary:], "stop_audio")
        assert _has(sent[boundary:], "barge_in", action="stop", reason="llm_stop")
        assert not _has(sent[boundary:], "input_candidate")
        assert bridge.directed == []
    finally:
        await _stop(session, runner)


async def test_session_stage2_classification_is_fenced_by_mute_control():
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_classifier(utterance: str, spoken_text: str):
        entered.set()
        await release.wait()
        return "send"

    session, bridge, sent, runner = await _playing_session(
        "那前端的快照更完了吗", classifier=slow_classifier
    )
    try:
        boundary = len(sent)
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await asyncio.wait_for(entered.wait(), 1.0)
        await session.set_muted(True)
        release.set()
        await asyncio.sleep(0.03)
        assert not _has(sent[boundary:], "stop_audio")
        assert not _has(sent[boundary:], "barge_in")
        assert bridge.directed == []
    finally:
        release.set()
        await _stop(session, runner)


async def test_session_attenuates_distant_speech_after_foreground_utterance():
    np = pytest.importorskip("numpy")

    class EnergySegmenter:
        def __init__(self):
            self.speaking = False
            self._buf = []

        def accept(self, samples):
            if float(np.max(np.abs(samples))) > 0.005:
                self.speaking = True
                self._buf.append(samples)
                return []
            if self.speaking:
                self.speaking = False
                seg = np.concatenate(self._buf)
                self._buf = []
                return [seg]
            return []

        def flush(self):
            return []

    class TwoTurnEngine(ScriptedEngine):
        def segmenter(self):
            return EnergySegmenter()

        def synthesize(self, text):
            return Speech(b"\x02\x00" * 24000 * 4, 24000)

    bridge = FakeBridge()
    session, sent = _session(None, bridge, poll_seconds=60)
    session.engine = TwoTurnEngine(["帮我看一下进度", "停一下"])
    runner = asyncio.create_task(session.run())
    try:
        # 1. Foreground user command at ~0.5 amplitude sets _foreground_rms.
        fg_pcm = (np.ones(3200) * 16000).astype("<i2").tobytes()
        await session.accept_audio(fg_pcm)
        await session.accept_audio(QUIET)
        await _until(lambda: len(bridge.directed) == 1)
        assert session._foreground_rms >= 0.4

        # 2. Agent starts speaking; distant voice (>12 dB weaker) says "停一下".
        await session._speak("正在播报详细测试结果。")
        await _until(lambda: _has(sent, "audio"))
        await session.set_playback(True)
        boundary = len(sent)
        distant_pcm = (np.ones(3200) * 800).astype("<i2").tobytes()  # ~0.024 amplitude
        await session.accept_audio(distant_pcm)
        await session.accept_audio(QUIET)
        await _until(
            lambda: _has(sent[boundary:], "barge_in", action="ignore", reason="background_noise")
        )
        assert not _has(sent[boundary:], "stop_audio")
    finally:
        await _stop(session, runner)


def test_direct_mode_websocket_lazily_wires_llm_barge_in_classifier(voice_app, monkeypatch):
    pytest.importorskip("numpy")
    client, bridge = voice_app
    monkeypatch.setattr(voice_api, "get_speech_engine", lambda s: ScriptedEngine("快递放门口就行"))

    async def fake_classify(utterance, spoken_text, endpoint, **kwargs):
        assert utterance == "快递放门口就行"
        return "ignore"

    monkeypatch.setattr("claude_hub.services.voice.intent.classify_barge_in", fake_classify)
    with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={_ticket(client)}") as ws:
        assert ws.receive_json()["mode"] == "direct"
        ws.send_json({"type": "audio_output", "enabled": True})
        ws.send_json({"type": "mute", "muted": False})
        ws.send_json({"type": "playback", "playing": True})
        ws.send_bytes(LOUD)
        ws.send_bytes(QUIET)
        seen = _receive_until(
            ws,
            lambda item: isinstance(item, dict)
            and item.get("type") == "barge_in"
            and item.get("action") == "ignore",
        )
        assert not _has(seen, "input_candidate")
        assert bridge.directed == []


def test_direct_mode_websocket_gracefully_handles_missing_llm_credentials(voice_app, monkeypatch):
    pytest.importorskip("numpy")
    client, bridge = voice_app
    monkeypatch.setattr(voice_api, "get_speech_engine", lambda s: ScriptedEngine("把这个改成蓝色"))
    monkeypatch.setattr(
        voice_api,
        "resolve_endpoint",
        lambda *args: (_ for _ in ()).throw(VoiceLLMError("no credentials")),
    )
    with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={_ticket(client)}") as ws:
        assert ws.receive_json()["mode"] == "direct"
        ws.send_json({"type": "audio_output", "enabled": True})
        ws.send_json({"type": "mute", "muted": False})
        ws.send_json({"type": "playback", "playing": True})
        ws.send_bytes(LOUD)
        ws.send_bytes(QUIET)
        seen = _receive_until(
            ws,
            lambda item: isinstance(item, dict) and item.get("type") == "input_candidate",
        )
        assert _has(seen, "input_candidate", text="把这个改成蓝色")
        assert bridge.directed == []


@pytest.mark.parametrize(
    "incomplete_text",
    [
        "你当前是我新加的那种半身对话的模式，这个。",
        "你可以介绍一下吗？就是你怎么和。",
        "首先，这里这个打断就不太智能。",
        "原来的对话。",
        "我想问一下。",
        "因为现在这个模型。",
        "然后还有就是。",
        "Can you check how this interacts with",
    ],
)
def test_incomplete_utterance_identifies_mid_breath_fragments(incomplete_text):
    assert is_incomplete_utterance(incomplete_text) is True


@pytest.mark.parametrize(
    "complete_text",
    [
        "好的。",
        "是的。",
        "不用。",
        "文件还在。",
        "帮我跑一下后端测试。",
        "然后还有就是你怎么和原来的自动化去交互？",
        "那前端的快照更完了吗？",
    ],
)
def test_incomplete_utterance_keeps_finished_sentences_complete(complete_text):
    assert is_incomplete_utterance(complete_text) is False


def test_join_spoken_clauses_merges_breath_breaks_cleanly():
    assert (
        join_spoken_clauses(["你可以介绍一下吗？就是你怎么和。", "原来的自动化去交互？"])
        == "你可以介绍一下吗？就是你怎么和原来的自动化去交互？"
    )
    assert (
        join_spoken_clauses(
            ["首先，这里这个打断就不太智能。", "然后还有就是你怎么和原来的自动化去交互？"]
        )
        == "首先，这里这个打断就不太智能，然后还有就是你怎么和原来的自动化去交互？"
    )


@pytest.mark.parametrize(
    "text",
    [
        "首先，这里这个打断就不太智能。",
        "不是那个意思，我是想问原来的对话怎么处理？",
        "你怎么和原来的自动化去交互？",
        "你刚才说的那个快照在哪里？",
        "我想问一下现在的测试状态",
    ],
)
def test_conversational_barge_ins_route_immediately_in_stage_one(text):
    decision = decide_utterance(text, overlapping=True, spoken_text=SPOKEN)
    assert decision.action == "send"


@pytest.mark.asyncio
async def test_llm_classifier_adds_reasoning_effort_none_for_seed_gateway_models():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content.decode())
        body = _sse(
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "INTERRUPT"}}
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    endpoint = LLMEndpoint(
        "anthropic",
        "https://relay.example.invalid",
        "key",
        "model_api/fast-reasoning",
        "preset:day1",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        action = await classify_barge_in("原来的对话。", SPOKEN, endpoint, client=client)
    assert action == "send"
    assert captured["body"]["thinking"] == {"type": "disabled"}
    assert captured["body"]["reasoning_effort"] == "none"


@pytest.mark.asyncio
async def test_breath_hold_merges_clauses_and_never_commits_while_user_resumes_speaking():
    pytest.importorskip("numpy")
    bridge = FakeBridge()
    session, sent = _session(
        None,
        bridge,
        poll_seconds=60,
        turn_hold_seconds=0.05,
        turn_incomplete_hold_seconds=0.18,
    )
    session.engine = ScriptedEngine(["你可以介绍一下吗？就是你怎么和。", "原来的自动化去交互？"])
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        # Wait past normal hold (50ms) while still inside incomplete hold (180ms): must not commit yet!
        await asyncio.sleep(0.09)
        assert bridge.directed == []
        # User inhales and starts speaking clause 2 before 180ms expires, holding the mic across the timer.
        await session.accept_audio(LOUD)
        await asyncio.sleep(0.14)
        assert bridge.directed == []
        # User finishes clause 2; merged sentence commits cleanly as a single turn.
        await session.accept_audio(QUIET)
        await _until(lambda: len(bridge.directed) == 1)
        assert bridge.directed[0][0].endswith("你可以介绍一下吗？就是你怎么和原来的自动化去交互？")
        assert _has(
            sent,
            "transcript",
            role="user",
            text="你可以介绍一下吗？就是你怎么和原来的自动化去交互？",
        )
    finally:
        await _stop(session, runner)


@pytest.mark.asyncio
async def test_overlapping_barge_in_stops_playback_immediately_before_breath_hold_expires():
    pytest.importorskip("numpy")
    bridge = FakeBridge()
    session, sent = _session(
        None,
        bridge,
        poll_seconds=60,
        turn_hold_seconds=0.08,
        turn_incomplete_hold_seconds=0.22,
    )
    session.engine = ScriptedEngine(
        ["首先，这里这个打断就不太智能。", "然后还有就是你怎么和原来的自动化去交互？"]
    )
    runner = asyncio.create_task(session.run())
    try:
        await session._speak(SPOKEN)
        await _until(lambda: _has(sent, "audio"))
        await session.set_playback(True)
        boundary = len(sent)

        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        # Playback must stop immediately on clause 1 without waiting 220ms for breath-hold!
        await _until(lambda: _has(sent[boundary:], "stop_audio"))
        assert bridge.directed == []

        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(lambda: len(bridge.directed) == 1)
        assert bridge.directed[0][0].endswith(
            "首先，这里这个打断就不太智能，然后还有就是你怎么和原来的自动化去交互？"
        )
    finally:
        await _stop(session, runner)


@pytest.mark.asyncio
async def test_early_barge_in_probe_cuts_playback_mid_sentence_while_user_still_speaking():
    np = pytest.importorskip("numpy")

    class AccumulatingSegmenter:
        def __init__(self):
            self.speaking = False
            self._buf = []

        def accept(self, samples):
            if float(np.max(np.abs(samples))) > 0.005:
                self.speaking = True
                self._buf.append(samples)
                return []
            if self.speaking:
                self.speaking = False
                seg = np.concatenate(self._buf)
                self._buf = []
                return [seg]
            return []

        def flush(self):
            return []

    class LongSpeechEngine(FakeEngine):
        def segmenter(self):
            return AccumulatingSegmenter()

        def synthesize(self, text):
            return Speech(b"\x02\x00" * 24000 * 4, 24000)

        def transcribe(self, samples, *, prefer_cpu=False, overlapping=False):
            if len(samples) < 16000:
                return "不是那个意思，我是想问"
            return "不是那个意思，我是想问原来的对话怎么处理？"

    bridge = FakeBridge()
    session, sent = _session(
        None,
        bridge,
        poll_seconds=60,
        early_barge_in_seconds=0.5,
    )
    session.engine = LongSpeechEngine()
    runner = asyncio.create_task(session.run())
    try:
        await session._speak(SPOKEN)
        await _until(lambda: _has(sent, "audio"))
        await session.set_playback(True)
        boundary = len(sent)

        # User speaks continuously for 0.6s without any silence frame yet.
        sustained_pcm = (np.ones(9600) * 20000).astype("<i2").tobytes()
        await session.accept_audio(sustained_pcm)
        await _until(lambda: _has(sent[boundary:], "stop_audio"))
        assert session._user_speaking is True
        assert bridge.directed == []

        # User continues and finishes their sentence; full turn is delivered once.
        tail_pcm = (np.ones(12800) * 20000).astype("<i2").tobytes()
        await session.accept_audio(tail_pcm)
        await session.accept_audio(QUIET)
        await _until(lambda: len(bridge.directed) == 1)
        assert bridge.directed[0][0].endswith("不是那个意思，我是想问原来的对话怎么处理？")
    finally:
        await _stop(session, runner)


@pytest.mark.asyncio
async def test_long_multi_clause_speech_coalesces_queued_utterances_without_busy_error():
    pytest.importorskip("numpy")
    import threading

    entered = threading.Event()
    release = threading.Event()
    asr_calls = []

    class SlowFirstEngine(FakeEngine):
        def transcribe(self, samples, *, prefer_cpu=False, overlapping=False):
            asr_calls.append(len(samples))
            if len(asr_calls) == 1:
                entered.set()
                assert release.wait(3)
                return "你觉得当前这种伴生会话好吗？"
            return "我做这种伴生对话是为了降低延迟，实现及时响应。"

    bridge = FakeBridge()
    session, sent = _session(
        None,
        bridge,
        poll_seconds=60,
        coalesce_utterances=True,
    )
    session.engine = SlowFirstEngine()
    runner = asyncio.create_task(session.run())
    try:
        # Clause 1 enters ASR and blocks while the user keeps speaking 6 more clauses.
        await session.accept_audio(LOUD)
        await session.accept_audio(QUIET)
        await _until(entered.is_set)
        for _ in range(6):
            await session.accept_audio(LOUD)
            await session.accept_audio(QUIET)
        assert not _has(sent, "error", message="Speech recognition is busy; please retry")
        release.set()
        await _until(lambda: len(bridge.directed) == 2)
        # All 6 queued follow-up segments coalesced into ONE single second ASR call!
        assert len(asr_calls) == 2
        assert asr_calls[1] > 1600 * 6
    finally:
        release.set()
        await _stop(session, runner)


@pytest.mark.asyncio
async def test_classify_barge_in_without_client_routes_through_proxy_rules_under_ipv6_no_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_hub.services import proxy_rules
    from claude_hub.services.voice import intent as voice_intent
    from tests.test_proxy_rules import resolved_proxy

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
    proxy_url = "http://127.0.0.1:9"
    monkeypatch.setenv("http_proxy", proxy_url)
    monkeypatch.setenv("https_proxy", proxy_url)
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1,::1,fe80::/10,fd00::/8")

    with pytest.raises(httpx.InvalidURL, match="Invalid port: ':'"):
        httpx.AsyncClient()

    real_factory = proxy_rules.create_async_client
    recorded_proxies: list[tuple[str, str | None, bool]] = []

    def wrapped_factory(api_base_url: str, **kwargs) -> httpx.AsyncClient:
        built = real_factory(api_base_url, **kwargs)
        recorded_proxies.append(
            (api_base_url, resolved_proxy(built, api_base_url), bool(built.trust_env))
        )
        body = _sse(
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "INTERRUPT"}}
        )
        built._mounts.clear()
        built._transport = httpx.MockTransport(
            lambda req: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=body
            )
        )
        return built

    monkeypatch.setattr(voice_intent, "create_async_client", wrapped_factory)

    ext_ep = LLMEndpoint("anthropic", "https://relay.example.invalid", "k", "haiku", "test")
    local_ep = LLMEndpoint("anthropic", "http://[::1]:11004", "k", "haiku", "local")

    assert await classify_barge_in("不对，重来。", SPOKEN, ext_ep) == "send"
    classifier = make_llm_barge_in_classifier(local_ep)
    assert await classifier("不对，重来。", SPOKEN) == "send"
    assert recorded_proxies == [
        ("https://relay.example.invalid", proxy_url, True),
        ("http://[::1]:11004", None, True),
    ]
