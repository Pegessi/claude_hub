"""Voice mode contracts with fake speech/LLM; real models only when installed."""

import asyncio
import json
import struct
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from claude_hub.api import voice as voice_api
from claude_hub.models import AgentStreamEvent, AgentStreamEventType, User
from claude_hub.services.voice import (
    ActivitySnapshot,
    LLMEndpoint,
    SentenceSplitter,
    Speech,
    VoiceCompanion,
    VoiceLLMError,
    VoiceSession,
    VoiceSettings,
    read_tail_events,
    resolve_endpoint,
    stream_reply,
    summarize_events,
)
from claude_hub.services.voice.engine import EngineStatus, SherpaSpeechEngine
from claude_hub.services.voice.session import SPOKEN_INPUT_NOTE


def _event(seq, kind, turn="t1", message_id=None, **payload):
    return AgentStreamEvent(
        stream_sequence=seq,
        session_id="s",
        workspace_id="w",
        tab_id="tab",
        agent_type="claude",
        type=kind,
        turn_id=turn,
        message_id=message_id,
        payload=payload,
        created_at="2026-10-22T00:00:00Z",
    )


# ---- sentence splitting / relay directive ---------------------------------


def _split(chunks):
    splitter = SentenceSplitter()
    out = []
    for chunk in chunks:
        out.extend(splitter.feed(chunk))
    out.extend(splitter.finish())
    return out, splitter.relay()


def test_splitter_streams_sentences_and_strips_markdown():
    sentences, relay = _split(
        ["测试**已经**通过。下一", "步要合并吗？", "Tests pass. Merge", " now"]
    )
    assert sentences == ["测试已经通过。", "下一步要合并吗？", "Tests pass.", "Merge now"]
    assert relay is None


def test_splitter_extracts_relay_split_across_chunks():
    sentences, relay = _split(["好的，我转告它。\n[", "[RELAY]] 请把分支合并到 main", " 并推送。"])
    assert sentences == ["好的，我转告它。"]
    assert relay == "请把分支合并到 main 并推送。"


def test_splitter_soft_breaks_long_clauses():
    text = "第一部分内容比较长，" * 10
    sentences, _ = _split([text])
    assert len(sentences) >= 2
    assert "".join(sentences).replace(" ", "") == text.replace(" ", "")


# ---- activity digest -------------------------------------------------------


def test_summary_reports_running_turn_and_recent_steps():
    events = [
        _event(0, AgentStreamEventType.TURN_STARTED, summary="修复登录"),
        _event(1, AgentStreamEventType.TOOL_CALL_STARTED, name="Bash", args={"command": "pytest"}),
        _event(2, AgentStreamEventType.TOOL_CALL_COMPLETED, status="failed"),
        _event(3, AgentStreamEventType.TEXT_DELTA, message_id="m1", text="两个测试"),
        _event(4, AgentStreamEventType.TEXT_DELTA, message_id="m1", text="失败了"),
        _event(5, AgentStreamEventType.THINKING_DELTA, text="secret thoughts"),
    ]
    snapshot = summarize_events(events)
    assert snapshot.running is True
    assert snapshot.last_sequence == 5
    assert "User request: 修复登录" in snapshot.digest
    assert "Tool Bash: pytest" in snapshot.digest
    assert "-> tool failed" in snapshot.digest
    assert "Agent said: 两个测试失败了" in snapshot.digest
    assert "secret" not in snapshot.digest


def test_summary_marks_completed_and_errored_turns():
    done = summarize_events(
        [
            _event(0, AgentStreamEventType.TURN_STARTED, summary="a"),
            _event(1, AgentStreamEventType.TURN_COMPLETED, status="completed"),
            _event(2, AgentStreamEventType.TURN_STARTED, turn="t2", summary="b"),
            _event(3, AgentStreamEventType.ERROR, turn="t2", message="boom"),
        ]
    )
    assert done.running is False
    assert (done.last_turn_id, done.last_turn_status) == ("t2", "error")
    assert summarize_events([]).digest == "The Chat has no activity yet."


def test_tail_reader_skips_partial_first_line(tmp_path):
    path = tmp_path / "s.jsonl"
    lines = [
        _event(i, AgentStreamEventType.TEXT_DELTA, text="x" * 50).model_dump_json()
        for i in range(40)
    ]
    path.write_text("\n".join(lines) + "\nnot json\n")
    events = read_tail_events(path, max_bytes=len(lines[0]) * 5)
    assert [e.stream_sequence for e in events] == [36, 37, 38, 39]
    assert read_tail_events(tmp_path / "missing.jsonl") == []


# ---- LLM endpoint resolution and streaming ---------------------------------


def _write_launch_env(home: Path, tab_id: str, env: dict) -> None:
    (home / "launch_env").mkdir(parents=True, exist_ok=True)
    (home / "launch_env" / f"{tab_id}.settings.json").write_text(json.dumps({"env": env}))


def test_endpoint_prefers_tab_launch_env_and_fast_model(tmp_path, monkeypatch):
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    _write_launch_env(
        tmp_path,
        "tab",
        {
            "ANTHROPIC_BASE_URL": "https://llm.example",
            "ANTHROPIC_AUTH_TOKEN": "tok",
            "ANTHROPIC_MODEL": "big",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "fast",
        },
    )
    endpoint = resolve_endpoint(VoiceSettings(_env_file=None), tmp_path, "tab")
    assert (endpoint.base_url, endpoint.model, endpoint.bearer) == (
        "https://llm.example",
        "fast",
        True,
    )
    assert endpoint.source == "Chat launch env"
    override = resolve_endpoint(VoiceSettings(_env_file=None, llm_model="mine"), tmp_path, "tab")
    assert override.model == "mine"
    with pytest.raises(VoiceLLMError):
        resolve_endpoint(VoiceSettings(_env_file=None), tmp_path, "other-tab")


def test_endpoint_explicit_openai_settings(tmp_path):
    settings = VoiceSettings(
        _env_file=None, llm_protocol="openai", llm_base_url="http://[::1]:8000/v1", llm_model="qwen"
    )
    endpoint = resolve_endpoint(settings, tmp_path, "tab")
    assert (endpoint.protocol, endpoint.model, endpoint.api_key) == ("openai", "qwen", "")
    with pytest.raises(VoiceLLMError):
        resolve_endpoint(VoiceSettings(_env_file=None, llm_base_url="http://x"), tmp_path, "tab")


def _sse(*items):
    return "".join(f"data: {json.dumps(item)}\n\n" for item in items) + "data: [DONE]\n\n"


async def _collect(endpoint, transport):
    async with httpx.AsyncClient(transport=transport) as client:
        return [
            chunk
            async for chunk in stream_reply(
                endpoint,
                "sys",
                [{"role": "user", "content": "hi"}],
                max_tokens=50,
                timeout=5,
                client=client,
            )
        ]


async def test_stream_reply_parses_anthropic_sse():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["headers"] = request.headers
        seen["body"] = json.loads(request.content)
        body = _sse(
            {"type": "message_start"},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "你好"}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "。"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        )
        return httpx.Response(200, text=body)

    endpoint = LLMEndpoint("anthropic", "https://llm.example/", "k", "fast", "test")
    assert await _collect(endpoint, httpx.MockTransport(handler)) == ["你好", "。"]
    assert seen["url"] == "https://llm.example/v1/messages"
    assert seen["headers"]["x-api-key"] == "k"
    assert seen["body"]["system"] == "sys" and seen["body"]["stream"] is True


async def test_stream_reply_parses_openai_sse_and_reports_http_errors():
    def ok(request):
        assert str(request.url) == "http://local/v1/chat/completions"
        assert json.loads(request.content)["messages"][0] == {"role": "system", "content": "sys"}
        return httpx.Response(
            200, text=_sse({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]})
        )

    endpoint = LLMEndpoint("openai", "http://local/v1", "", "m", "test")
    assert await _collect(endpoint, httpx.MockTransport(ok)) == ["ok"]
    with pytest.raises(VoiceLLMError, match="HTTP 401"):
        await _collect(endpoint, httpx.MockTransport(lambda r: httpx.Response(401, text="no")))


# ---- companion conversation memory -----------------------------------------


async def test_companion_keeps_alternating_history_and_relays():
    calls = []

    async def fake_stream(system, messages):
        calls.append((system, messages))
        for part in ["收到，已转告。", "\n[[RELAY]] 运行全部测试"]:
            yield part

    companion = VoiceCompanion(fake_stream)
    snapshot = ActivitySnapshot(digest="DIGEST", running=False, last_turn_status="completed")
    chunks = [c async for c in companion.respond(snapshot, user_text="跑一下测试")]
    assert [(c.kind, c.text) for c in chunks] == [
        ("speech", "收到，已转告。"),
        ("relay", "运行全部测试"),
    ]
    assert "DIGEST" not in calls[0][0]
    assert "DIGEST" in calls[0][1][0]["content"]
    assert "idle;" in calls[0][1][0]["content"]
    notice = [c async for c in companion.respond(snapshot, notice="completed")]
    assert all(c.kind == "speech" for c in notice)
    roles = [m["role"] for m in calls[1][1]]
    assert roles == ["user", "assistant", "user"]
    assert "[[RELAY]] 运行全部测试" in calls[1][1][1]["content"]


# ---- session orchestration with fakes ---------------------------------------


class FakeSegmenter:
    def __init__(self):
        self.speaking = False

    def accept(self, samples):
        loud = max((abs(float(x)) for x in samples), default=0.0) > 0.5
        if loud:
            self.speaking = True
            return []
        if self.speaking:
            self.speaking = False
            return [samples]
        return []

    def flush(self):
        return []


class FakeEngine:
    def status(self):
        return EngineStatus(True)

    def segmenter(self):
        return FakeSegmenter()

    def transcribe(self, samples):
        return "进展如何"

    def synthesize(self, text):
        return Speech(b"\x01\x00" * 4, 24000)

    def warm_up(self):
        pass

    def backends(self):
        return {"asr": "cpu", "tts": "cpu"}


class FakeBridge:
    def __init__(self):
        self.snapshots = [ActivitySnapshot("d", running=True, last_turn_id="t1")]
        self.relayed = []
        self.directed = []
        self.event_log = []
        self.receipts = {}

    async def snapshot(self, tab_id):
        return self.snapshots[0] if len(self.snapshots) == 1 else self.snapshots.pop(0)

    async def updates(self, tab_id, since, anchor=""):
        if False:
            yield ActivitySnapshot("", False)

    async def matches(self, tab_id, since, anchor):
        return True

    async def completed_turns(self, tab_id, through):
        return set()

    async def events(self, tab_id, since, anchor=""):
        events = [event for event in self.event_log if event.stream_sequence > since]
        return events, max([since, *[event.stream_sequence for event in events]]), "", False

    async def relay(self, tab_id, text, call_id):
        self.relayed.append(text)
        return {"message_id": "m1", "state": "queued"}

    async def direct(self, tab_id, text, call_id):
        self.directed.append((text, call_id))
        identity = f"m{len(self.directed)}"
        self.receipts[identity] = {"message_id": identity, "state": "queued"}
        return self.receipts[identity]

    async def receipt(self, tab_id, message_id):
        return self.receipts[message_id]

    async def recall(self, tab_id, query):
        return "No old worker messages."


def _session(stream, bridge=None, **kwargs):
    sent = []

    async def send_json(payload):
        sent.append(payload)

    async def send_bytes(data):
        sent.append(data)

    session = VoiceSession(
        "tab",
        FakeEngine(),
        VoiceCompanion(stream) if stream is not None else None,
        bridge or FakeBridge(),
        send_json,
        send_bytes,
        **kwargs,
    )
    return session, sent


async def _until(predicate, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met")
        await asyncio.sleep(0.01)


def _has(sent, kind, **fields):
    return any(
        isinstance(item, dict)
        and item.get("type") == kind
        and all(item.get(key) == value for key, value in fields.items())
        for item in sent
    )


async def _stop(session, runner):
    session.close()
    runner.cancel()
    await asyncio.wait_for(asyncio.gather(runner, return_exceptions=True), timeout=2)


async def test_session_voice_turn_speaks_and_relays():
    pytest.importorskip("numpy")

    async def stream(system, messages):
        yield "好的，我去安排。"
        yield "\n[[RELAY]] 开始写测试"

    bridge = FakeBridge()
    session, sent = _session(stream, bridge, poll_seconds=60)
    runner = asyncio.create_task(session.run())
    try:
        loud = struct.pack("<h", 30000) * 1600
        quiet = b"\x00\x00" * 1600
        await session.accept_audio(loud)
        await session.accept_audio(quiet)
        await _until(lambda: _has(sent, "relay") and any(isinstance(m, bytes) for m in sent))
        assert _has(sent, "vad", speaking=True)
        assert _has(sent, "transcript", role="user", text="进展如何")
        assert bridge.relayed == [SPOKEN_INPUT_NOTE + "开始写测试"]
        assert _has(sent, "relay", ok=True, text="开始写测试")
        assert _has(sent, "relay", ok=True, message_id="m1")
        for index, message in enumerate(sent):
            if isinstance(message, dict) and message.get("type") == "audio":
                assert isinstance(sent[index + 1], bytes)
        replies = [item for item in sent if isinstance(item, dict) and item.get("type") == "reply"]
        assert all(item["turn_id"] == replies[0]["turn_id"] for item in replies)
        assert not any("已加入工作会话的消息队列" in item["text"] for item in replies)
    finally:
        await _stop(session, runner)


async def test_session_acknowledges_slow_llm_without_recording_filler():
    async def slow(system, messages):
        await asyncio.sleep(0.2)
        yield "测试都通过了。"

    session, sent = _session(slow, poll_seconds=60, filler_delay=0.05)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("进展？")
        await _until(lambda: _has(sent, "reply", text="测试都通过了。"))
        kinds = [m.get("type") if isinstance(m, dict) else "pcm" for m in sent]
        assert kinds.index("audio") < kinds.index("reply")
        assert not _has(sent, "reply", text="嗯，我看一下。")
        assert "嗯，我看一下。" not in str(session.companion.history_lines())
    finally:
        await _stop(session, runner)


async def test_session_speaks_relay_failure():
    async def stream(system, messages):
        yield "好的。"
        yield "\n[[RELAY]] 合并分支"

    class Broken(FakeBridge):
        async def relay(self, tab_id, text, call_id):
            raise RuntimeError("Chat inbox backlog limit reached")

    session, sent = _session(stream, Broken(), poll_seconds=60)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("合并吧")
        await _until(lambda: _has(sent, "reply", text="转交失败了，请查看文字提示。"))
        relay = next(m for m in sent if isinstance(m, dict) and m.get("type") == "relay")
        assert relay["ok"] is False and "backlog" in relay["error"]
        assert "Delivery was not confirmed" in str(session.companion._history)
    finally:
        await _stop(session, runner)


async def test_explicit_interrupt_stops_audio_but_finishes_instruction():
    release = asyncio.Event()

    async def slow_stream(system, messages):
        yield "第一句。"
        await release.wait()
        yield "后续文字仍然保留。\n[[RELAY]] 开始写测试"

    bridge = FakeBridge()
    session, sent = _session(slow_stream, bridge, poll_seconds=60)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("执行测试")
        await _until(lambda: _has(sent, "audio"))
        boundary = len(sent)
        await session.interrupt()
        assert _has(sent[boundary:], "stop_audio")
        release.set()
        await _until(lambda: _has(sent, "relay", ok=True))
        assert bridge.relayed == ["开始写测试"]
        assert _has(sent, "relay", ok=True, text="开始写测试")
        assert _has(sent, "reply", text="后续文字仍然保留。")
        assert not any(isinstance(item, bytes) for item in sent[boundary:])
    finally:
        release.set()
        await _stop(session, runner)


async def test_session_announces_finished_worker_turn():
    async def stream(system, messages):
        assert "Hub notice" in messages[-1]["content"]
        yield "任务完成了。"

    bridge = FakeBridge()
    bridge.snapshots = [
        ActivitySnapshot("d", running=True, last_turn_id="t1"),
        ActivitySnapshot("d", running=False, last_turn_id="t1", last_turn_status="completed"),
    ]
    session, sent = _session(stream, bridge, poll_seconds=0.01)
    runner = asyncio.create_task(session.run())
    try:
        await _until(lambda: _has(sent, "reply", text="任务完成了。"))
        assert _has(sent, "worker", running=True) and _has(sent, "worker", running=False)
    finally:
        await _stop(session, runner)


async def test_session_run_exits_when_cancelled_mid_reply():
    async def hang(system, messages):
        await asyncio.sleep(3600)
        yield "never"

    session, _ = _session(hang, poll_seconds=60, filler_delay=0)
    runner = asyncio.create_task(session.run())
    await session.accept_text("在吗")
    await _until(lambda: session._reply is not None)
    await _stop(session, runner)
    assert runner.done()


async def test_session_survives_failures_before_the_reply():
    calls = []

    async def stream(system, messages):
        yield "好的。"

    class Flaky(FakeBridge):
        async def updates(self, tab_id, since, anchor=""):
            calls.append(tab_id)
            if len(calls) == 1:
                raise RuntimeError("stream gone")
            if False:
                yield ActivitySnapshot("", False)

    session, sent = _session(stream, Flaky(), poll_seconds=60)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("第一次")
        await _until(lambda: _has(sent, "error", message="stream gone"))
        await session.accept_text("第二次")
        await _until(lambda: _has(sent, "reply", text="好的。"))
    finally:
        await _stop(session, runner)


async def test_speech_onset_does_not_cancel_or_silence_an_utterance_being_understood():
    pytest.importorskip("numpy")
    release = asyncio.Event()

    async def stream(system, messages):
        await release.wait()
        yield "收到。"

    session, sent = _session(stream, poll_seconds=60, filler_delay=0)
    runner = asyncio.create_task(session.run())
    try:
        await session.accept_text("问题一")
        await _until(lambda: session._state == "thinking")
        boundary = len(sent)
        await session.accept_audio(struct.pack("<h", 30000) * 1600)
        release.set()
        await _until(lambda: _has(sent, "reply", text="收到。"))
        await _until(lambda: _has(sent, "audio"))
        assert not _has(sent[boundary:], "stop_audio")
    finally:
        release.set()
        await _stop(session, runner)


def test_splitter_only_treats_relay_marker_as_control():
    sentences, relay = _split(["参考 [[1]] 文档。", "好的？！", "然后", "[[RE", "LAY]] 做 X"])
    assert sentences == ["参考 [[1]] 文档。", "好的？", "然后"]
    assert relay == "做 X"


async def test_interrupted_reply_does_not_record_an_unsent_relay():
    async def stream(system, messages):
        yield "我转告它。"
        yield "\n[[RELAY]] 合并"

    companion = VoiceCompanion(stream)
    replies = companion.respond(ActivitySnapshot("d", running=False), user_text="合并吧")
    assert (await replies.__anext__()).kind == "speech"
    await replies.aclose()
    assert "[[RELAY]]" not in companion._history[-1]["content"]
    assert "nothing was relayed" in companion._history[-1]["content"]


# ---- routes ----------------------------------------------------------------


@pytest.fixture
def voice_app(monkeypatch, tmp_path):
    engine = FakeEngine()
    bridge = FakeBridge()
    bridge.snapshots = [ActivitySnapshot("d", running=False)]
    monkeypatch.setattr(voice_api, "get_speech_engine", lambda settings: engine)
    monkeypatch.setattr(voice_api, "get_voice_settings", lambda: VoiceSettings(_env_file=None))
    monkeypatch.setattr(voice_api, "resolve_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(voice_api, "_is_dot", lambda tab_id: tab_id == "dot")
    monkeypatch.setattr(voice_api, "_tickets", {})
    monkeypatch.setattr(voice_api, "_connections", {})
    monkeypatch.setattr(
        voice_api,
        "resolve_endpoint",
        lambda *a: LLMEndpoint("anthropic", "https://llm.example", "k", "fast", "t"),
    )
    monkeypatch.setattr(voice_api, "HubChatBridge", lambda user: bridge)
    monkeypatch.setattr(
        voice_api.ttyd_manager,
        "get_tab",
        lambda tab_id: SimpleNamespace(created_at=datetime(2026, 10, 23, tzinfo=timezone.utc)),
    )

    def require_tab(tab_id):
        if tab_id not in {"tab", "t2", "dot"}:
            raise HTTPException(404, "Chat tab not found")
        return "incarnation-" + tab_id

    monkeypatch.setattr(voice_api, "_require_tab", require_tab)

    async def fake_reply(endpoint, system, messages, **kwargs):
        yield "你好。"

    monkeypatch.setattr(voice_api, "stream_reply", fake_reply)
    app = FastAPI()
    app.include_router(voice_api.router)
    app.dependency_overrides[voice_api.get_current_user] = lambda: User(
        open_id="local", name="Local", email="l@x"
    )
    with TestClient(app) as client:
        yield client, bridge


def _ticket(client, tab="tab", mode=None):
    response = client.post(
        f"/api/voice/tabs/{tab}/ticket", **({"json": {"mode": mode}} if mode else {})
    )
    assert response.status_code == 200
    return response.json()["ticket"]


def _receive_until(ws, predicate, *, max_frames=40):
    seen = []
    for _ in range(max_frames):
        message = ws.receive()
        item = (
            message.get("bytes")
            if message.get("bytes") is not None
            else json.loads(message["text"])
        )
        seen.append(item)
        if predicate(item):
            return seen
    raise AssertionError("Expected voice event was not received")


def test_status_route_hides_secrets_and_validates_tab(voice_app):
    client, _ = voice_app
    body = client.get("/api/voice/status", params={"tab_id": "tab"}).json()
    assert body["available"] is True
    assert body["modes"] == ["direct", "companion"]
    assert body["llm"] == {"protocol": "anthropic", "model": "fast", "source": "t"}
    assert "api_key" not in str(body)
    assert client.get("/api/voice/status", params={"tab_id": "../x"}).status_code == 404
    assert client.post("/api/voice/tabs/nope/ticket").status_code == 404


def test_websocket_defaults_to_direct_typed_input_without_companion(voice_app, monkeypatch):
    client, bridge = voice_app
    monkeypatch.setattr(
        voice_api,
        "resolve_endpoint",
        lambda *args: pytest.fail("Direct mode must not resolve a companion LLM"),
    )
    with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={_ticket(client)}") as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready" and ready["mode"] == "direct" and "llm" not in ready
        ws.send_json({"type": "text", "text": "继续工作", "call_id": "typed-1"})
        seen = _receive_until(
            ws, lambda item: isinstance(item, dict) and item.get("type") == "delivery"
        )
        assert _has(seen, "transcript", role="user", text="继续工作", call_id="typed-1")
        assert _has(seen, "delivery", state="queued", call_id="typed-1")
        assert not any(isinstance(item, bytes) for item in seen)
        assert bridge.directed == [("继续工作", "voice-typed-1")]


def test_websocket_ready_lists_voices_and_accepts_selection(voice_app, monkeypatch):
    client, _ = voice_app
    selected = []
    original = voice_api.VoiceSession.set_voice

    def record(self, voice):
        selected.append(voice)
        original(self, voice)

    monkeypatch.setattr(voice_api.VoiceSession, "set_voice", record)
    with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={_ticket(client)}") as ws:
        ready = ws.receive_json()
        assert ready["voices"] == [{"id": "default", "label": "Default"}]
        ws.send_json({"type": "voice", "id": "fairy_c"})
        ws.send_json({"type": "text", "text": "继续", "call_id": "voice-sel"})
        _receive_until(ws, lambda item: isinstance(item, dict) and item.get("type") == "delivery")
    assert selected == ["fairy_c"]


def test_websocket_companion_restores_history_and_requires_audio_opt_in(voice_app):
    client, _ = voice_app
    with client.websocket_connect(
        f"/api/voice/tabs/tab/ws?ticket={_ticket(client, mode='companion')}"
    ) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready" and ready["llm"]["model"] == "fast"
        assert ws.receive_json() == {"type": "history", "lines": []}
        ws.send_json({"type": "text", "text": "进展？", "call_id": "one"})
        seen = _receive_until(
            ws, lambda item: isinstance(item, dict) and item.get("type") == "reply"
        )
        assert _has(seen, "transcript", role="user", text="进展？", call_id="one")
        assert _has(seen, "reply", text="你好。")
        assert not any(isinstance(item, bytes) for item in seen)
        # The complete persisted reply is committed before the turn returns to listening.
        _receive_until(
            ws,
            lambda item: isinstance(item, dict)
            and item.get("type") == "state"
            and item.get("state") == "listening",
        )
    with client.websocket_connect(
        f"/api/voice/tabs/tab/ws?ticket={_ticket(client, mode='companion')}"
    ) as ws:
        ws.receive_json()
        history = ws.receive_json()
        assert history["type"] == "history"
        assert {"role": "user", "text": "进展？"} in history["lines"]
        assert {"role": "assistant", "text": "你好。"} in history["lines"]
        ws.send_bytes(b"\x00" * (voice_api.MAX_AUDIO_FRAME_BYTES + 2))
        ws.send_json({"type": "audio_output", "enabled": True})
        ws.send_json({"type": "text", "text": "再说一次", "call_id": "two"})
        seen = _receive_until(ws, lambda item: isinstance(item, bytes))
        assert seen[-2] == {"type": "audio", "sample_rate": 24000, "id": 1}


@pytest.mark.parametrize("query", ["", "?ticket=forged", "reuse", "other-tab"])
def test_websocket_requires_single_use_ticket_for_this_tab(voice_app, query):
    client, _ = voice_app
    if query == "reuse":
        ticket = _ticket(client)
        with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={ticket}") as ws:
            ws.receive_json()
        query = f"?ticket={ticket}"
    elif query == "other-tab":
        query = f"?ticket={_ticket(client, 't2')}"
    with client.websocket_connect(f"/api/voice/tabs/tab/ws{query}") as ws:
        assert ws.receive_json() == {
            "type": "error",
            "fatal": True,
            "message": "Voice session ticket is invalid or expired",
        }


def test_missing_speech_engine_keeps_typed_input_available(voice_app, monkeypatch):
    client, bridge = voice_app

    class Missing(FakeEngine):
        def status(self):
            return EngineStatus(False, "models missing", ["x"])

        def segmenter(self):
            pytest.fail("Unavailable engine must never receive audio")

    monkeypatch.setattr(voice_api, "get_speech_engine", lambda settings: Missing())
    with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={_ticket(client)}") as ws:
        assert ws.receive_json()["audio_available"] is False
        ws.send_json({"type": "mute", "muted": False})
        ws.send_bytes(b"\x01\x00" * 800)
        ws.send_json({"type": "text", "text": "继续", "call_id": "fallback"})
        seen = _receive_until(
            ws, lambda item: isinstance(item, dict) and item.get("type") == "delivery"
        )
        assert _has(seen, "delivery", state="queued")
        assert bridge.directed == [("继续", "voice-fallback")]


def test_dot_supports_both_direct_and_companion_sessions(voice_app, monkeypatch):
    client, bridge = voice_app
    status = client.get("/api/voice/status", params={"tab_id": "dot"}).json()
    assert status["is_dot"] is True
    assert status["modes"] == ["direct", "companion"]
    assert status["llm"] == {"protocol": "anthropic", "model": "fast", "source": "t"}
    assert "companion_llm" in status

    with client.websocket_connect(f"/api/voice/tabs/dot/ws?ticket={_ticket(client, 'dot')}") as ws:
        ready_direct = ws.receive_json()
        assert ready_direct["mode"] == "direct" and "llm" not in ready_direct
        ws.send_json({"type": "text", "text": "安排测试", "call_id": "dot-message"})
        _receive_until(ws, lambda item: isinstance(item, dict) and item.get("type") == "delivery")
        assert bridge.directed == [("安排测试", "voice-dot-message")]

    async def fake_relay_reply(endpoint, system, messages, **kwargs):
        yield "好的，已转达给 Dot。\n[[RELAY]] 检查最新任务状态"

    monkeypatch.setattr(voice_api, "stream_reply", fake_relay_reply)
    with client.websocket_connect(
        f"/api/voice/tabs/dot/ws?ticket={_ticket(client, 'dot', mode='companion')}"
    ) as ws:
        ready_comp = ws.receive_json()
        assert ready_comp["mode"] == "companion" and ready_comp["llm"]["model"] == "fast"
        assert ws.receive_json() == {"type": "history", "lines": []}
        ws.send_json(
            {"type": "text", "text": "帮我催一下 Dot 检查最新任务状态", "call_id": "dot-comp-1"}
        )
        seen = _receive_until(
            ws, lambda item: isinstance(item, dict) and item.get("type") == "relay"
        )
        assert _has(seen, "reply", text="好的，已转达给 Dot。")
        assert _has(seen, "relay", ok=True, text="检查最新任务状态")
        assert bridge.relayed == ["检查最新任务状态"]


# ---- real local models (optional) -------------------------------------------


def test_real_engine_round_trip_when_models_installed():
    np = pytest.importorskip("numpy")
    engine = SherpaSpeechEngine(VoiceSettings(_env_file=None))
    if not engine.status().available:
        pytest.skip("voice extra or local models not installed")
    speech = engine.synthesize("后端测试已经通过。")
    assert speech.sample_rate > 0 and len(speech.pcm) > 1000
    samples = np.frombuffer(speech.pcm, dtype="<i2").astype(np.float32) / 32768.0
    ratio = speech.sample_rate / 16000
    resampled = samples[(np.arange(int(len(samples) / ratio)) * ratio).astype(int)]
    padded = np.concatenate([np.zeros(8000, np.float32), resampled, np.zeros(16000, np.float32)])
    segmenter = engine.segmenter()
    segments = segmenter.accept(padded) + segmenter.flush()
    assert segments
    text = engine.transcribe(np.concatenate(segments))
    assert "测试" in text


@pytest.mark.parametrize(
    "scenario,status",
    [
        ("missing", 404),
        ("managed", 409),
        ("terminal", 409),
        ("no-stream", 409),
        ("non-native", 409),
        ("native", None),
    ],
)
def test_voice_requires_available_native_unmanaged_chat(monkeypatch, scenario, status):
    from claude_hub.api import agent_stream
    from claude_hub.api.routes.agent_stream import dispatch, messages

    tab = SimpleNamespace(
        managed_session_id="managed" if scenario == "managed" else None,
        session_kind="terminal" if scenario == "terminal" else voice_api.SessionKind.CHAT,
    )
    monkeypatch.setattr(
        voice_api.ttyd_manager, "get_tab", lambda tab_id: None if scenario == "missing" else tab
    )
    checks = []
    monkeypatch.setattr(
        dispatch, "require_tab_input_available", lambda tab_id: checks.append(tab_id)
    )
    monkeypatch.setattr(
        agent_stream,
        "_terminal_tab_stream_session",
        lambda tab_id: None if scenario == "no-stream" else SimpleNamespace(),
    )
    monkeypatch.setattr(agent_stream, "_is_chat_native", lambda session: scenario != "non-native")
    monkeypatch.setattr(
        messages, "_target", lambda tab_id: SimpleNamespace(incarnation="stable-incarnation")
    )
    if status is not None:
        with pytest.raises(HTTPException) as error:
            voice_api._require_tab("tab")
        assert error.value.status_code == status
    else:
        assert voice_api._require_tab("tab") == "stable-incarnation"
        assert checks == ["tab"]


def test_ticket_is_invalidated_when_chat_incarnation_changes(voice_app, monkeypatch):
    client, _ = voice_app
    ticket = _ticket(client)
    monkeypatch.setattr(voice_api, "_require_tab", lambda tab_id: "new-incarnation")
    with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={ticket}") as ws:
        message = ws.receive_json()
        assert message["type"] == "error" and message["fatal"]
        assert "Chat changed" in message["message"]


def test_second_connection_smoothly_supersedes_active_chat_voice_session(voice_app):
    client, _ = voice_app
    first_ticket, second_ticket = _ticket(client), _ticket(client)
    with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={first_ticket}") as first:
        assert first.receive_json()["type"] == "ready"
        with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={second_ticket}") as second:
            assert second.receive_json()["type"] == "ready"
            evicted = _receive_until(
                first,
                lambda item: isinstance(item, dict)
                and item.get("type") == "error"
                and item.get("fatal") is True,
            )
            assert _has(
                evicted,
                "error",
                fatal=True,
                code="superseded",
                message="Voice mode was opened in another window or session.",
            )
            close_frame = first.receive()
            assert close_frame["type"] == "websocket.close"
            assert close_frame["code"] == 4010
            second.send_json({"type": "text", "text": "Taken over cleanly", "call_id": "new-owner"})
            seen = _receive_until(
                second, lambda item: isinstance(item, dict) and item.get("type") == "delivery"
            )
            assert _has(seen, "delivery", state="queued", call_id="new-owner")


async def test_dot_direct_and_relay_delivery_yield_and_wake_inbox(monkeypatch):
    from claude_hub.api import agent_stream
    from claude_hub.api.routes.agent_stream import dispatch, messages

    calls = []

    class Inbox:
        async def enqueue(self, tab_id, open_id, actor, payload, **kwargs):
            calls.append(("enqueue", tab_id, actor, payload.message, payload.call_id))
            return SimpleNamespace(
                model_dump=lambda **kwargs: {"message_id": "m", "state": "queued"}
            )

        def wake(self):
            calls.append(("wake",))

    async def yield_turn(tab_id, session, manager):
        calls.append(("yield", tab_id))

    monkeypatch.setattr(voice_api, "_require_tab", lambda tab_id: "incarnation")
    monkeypatch.setattr(voice_api, "_is_dot", lambda tab_id: True)
    monkeypatch.setattr(messages, "get_inbox", lambda: Inbox())
    monkeypatch.setattr(dispatch, "yield_dot_turn", yield_turn)
    monkeypatch.setattr(
        agent_stream, "_terminal_tab_session_or_404", lambda tab_id: SimpleNamespace()
    )
    monkeypatch.setattr(agent_stream, "_get_tab_tailer_manager", lambda: object())
    bridge = voice_api.HubChatBridge(User(open_id="local", name="Local", email="l@x"))
    receipt = await bridge.direct("dot", "Arrange tests", "id-1")
    assert receipt["state"] == "queued"
    assert calls == [
        ("enqueue", "dot", "voice input", "Arrange tests", "id-1"),
        ("yield", "dot"),
        ("wake",),
    ]
    calls.clear()
    relay_receipt = await bridge.relay("dot", "Run full verification", "id-2")
    assert relay_receipt["state"] == "queued"
    assert calls == [
        (
            "enqueue",
            "dot",
            "voice companion",
            voice_api.RELAY_PREFIX + "Run full verification",
            "id-2",
        ),
        ("yield", "dot"),
        ("wake",),
    ]


@pytest.mark.parametrize("stage", ["asr", "tts"])
def test_websocket_close_waits_for_owned_native_inference(voice_app, monkeypatch, stage):
    if stage == "asr":
        pytest.importorskip("numpy")

    import threading

    client, _ = voice_app
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    class BlockingNative(FakeEngine):
        def native_call(self):
            entered.set()
            try:
                assert release.wait(3), "test did not release the native inference"
            finally:
                finished.set()

        def transcribe(self, samples):
            if stage == "asr":
                self.native_call()
            return super().transcribe(samples)

        def synthesize(self, text):
            if stage == "tts":
                self.native_call()
            return super().synthesize(text)

    monkeypatch.setattr(voice_api, "get_speech_engine", lambda settings: BlockingNative())
    mode = "direct" if stage == "asr" else "companion"
    release_later = None
    try:
        with client.websocket_connect(
            f"/api/voice/tabs/tab/ws?ticket={_ticket(client, mode=mode)}"
        ) as ws:
            assert ws.receive_json()["type"] == "ready"
            if stage == "asr":
                ws.send_json({"type": "mute", "muted": False})
                ws.send_bytes(struct.pack("<h", 30000) * 1600)
                ws.send_bytes(b"\x00\x00" * 1600)
            else:
                ws.send_json({"type": "audio_output", "enabled": True})
                ws.send_json({"type": "text", "text": "Say hello", "call_id": "native-close"})
            assert entered.wait(2), "native inference was never started"
            # Let close race with an active C-extension-style call. The route must
            # retain ownership until that thread returns, not merely cancel asyncio.
            release_later = threading.Timer(0.1, release.set)
            release_later.start()
        assert finished.is_set(), "WebSocket cleanup returned with native work still running"
        assert "tab" not in voice_api._connections
    finally:
        release.set()
        if release_later is not None:
            release_later.cancel()
            release_later.join(timeout=1)


def test_splitter_uses_first_clause_budget_then_normal_budget():
    splitter = SentenceSplitter()
    first = "第一部分内容比较长，"
    rest = "第二部分内容还需要继续解释"
    assert splitter.feed(first + rest) == [first]
    # The later clause has a comma but remains below the regular 60-char limit.
    assert splitter.feed("，后面继续补充") == []
    assert splitter.finish() == [rest + "，后面继续补充"]
    short = SentenceSplitter()
    assert short.feed("嗯，" + "长" * 25) == []
    colon = SentenceSplitter()
    assert colon.feed("我先解释当前的情况：" + "长" * 20) == ["我先解释当前的情况："]
    # When a sentence has an earlier primary comma followed by `、` enumeration items,
    # SentenceSplitter prefers the primary comma instead of slicing inside the `、` list.
    enum_sp = SentenceSplitter()
    j798_text = (
        "晚上好。刚才那份语音界面分析已经完成，核心是三个 P0：接 Stop turn、"
        "监听失败要可见、打断后别错误回到 listening。你想继续听细节，还是决定下一步验证或修复？"
    )
    chunks = []
    for i in range(0, len(j798_text), 4):
        chunks.extend(enum_sp.feed(j798_text[i : i + 4]))
    chunks.extend(enum_sp.finish())
    assert any(
        "核心是三个 P0：接 Stop turn、监听失败要可见、打断后别错误回到 listening" in c
        for c in chunks
    )


def test_splitter_first_clause_preserves_split_control_directive():
    splitter = SentenceSplitter()
    first = "第一部分内容比较长，"
    assert splitter.feed(first + "后续解释内容也有很多很多字[") == [first]
    assert splitter.feed("[RELAY]] Run tests") == ["后续解释内容也有很多很多字"]
    assert splitter.relay() == "Run tests"


def test_websocket_controls_flush_backend_and_speed(voice_app, monkeypatch):
    client, _ = voice_app
    calls = []
    original_speed = voice_api.VoiceSession.set_speed

    async def flush(self):
        calls.append(("flush",))

    def speed(self, value):
        original_speed(self, value)
        calls.append(("speed", self.speed))

    monkeypatch.setattr(voice_api.VoiceSession, "flush_audio", flush)
    monkeypatch.setattr(voice_api.VoiceSession, "set_speed", speed)
    with client.websocket_connect(f"/api/voice/tabs/tab/ws?ticket={_ticket(client)}") as ws:
        ready = ws.receive_json()
        assert ready["backends"] == {"asr": "cpu", "tts": "cpu"}
        ws.send_json({"type": "flush"})
        ws.send_json({"type": "backend", "mode": "cpu"})
        ws.send_json({"type": "backend", "mode": "auto"})
        ws.send_json({"type": "backend", "mode": "invalid"})
        ws.send_json({"type": "speed", "speed": True})
        ws.send_json({"type": "speed", "speed": "fast"})
        ws.send_json({"type": "speed", "speed": 2.5})
        ws.send_json({"type": "text", "text": "Continue", "call_id": "controls"})
        seen = _receive_until(
            ws, lambda item: isinstance(item, dict) and item.get("type") == "delivery"
        )
        assert (
            len([item for item in seen if isinstance(item, dict) and item["type"] == "backends"])
            == 2
        )
    assert calls == [("flush",), ("speed", 1.8)]


def test_ticket_warms_engine_once_without_blocking_and_skips_minimal_engines(
    voice_app, monkeypatch
):
    import threading

    client, _ = voice_app
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    class Warmable(FakeEngine):
        calls = 0

        def warm_up(self):
            self.calls += 1
            entered.set()
            try:
                assert release.wait(3)
            finally:
                finished.set()

    engine = Warmable()
    monkeypatch.setattr(voice_api, "get_speech_engine", lambda settings: engine)
    try:
        assert _ticket(client)
        assert entered.wait(1) and not finished.is_set()
        assert _ticket(client)
        assert engine.calls == 1
        release.set()
        assert finished.wait(1)
        assert _ticket(client) and engine.calls == 1
        monkeypatch.setattr(voice_api, "get_speech_engine", lambda settings: object())
        assert _ticket(client)
    finally:
        release.set()
        assert finished.wait(1)


def test_websocket_compaction_is_cancelled_before_http_client_closes(voice_app, monkeypatch):
    import threading

    from claude_hub.services.voice.companion import COMPACTION_PROMPT

    client, _ = voice_app
    started, cancelled = threading.Event(), threading.Event()
    closed_during_summary = []
    original = voice_api.VoiceCompanion

    def companion(*args, **kwargs):
        result = original(*args, **kwargs, compact_after_chars=700)
        for index in range(12):
            result.history.append("user", f"earlier {index}" + "x" * 100)
        return result

    async def model(endpoint, system, messages, **kwargs):
        if system == COMPACTION_PROMPT:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed_during_summary.append(kwargs["client"].is_closed)
                cancelled.set()
        else:
            yield "Immediate answer."

    monkeypatch.setattr(voice_api, "VoiceCompanion", companion)
    monkeypatch.setattr(voice_api, "stream_reply", model)
    with client.websocket_connect(
        f"/api/voice/tabs/tab/ws?ticket={_ticket(client, mode='companion')}"
    ) as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "text", "text": "Progress?", "call_id": "summary-close"})
        seen = _receive_until(
            ws, lambda item: isinstance(item, dict) and item.get("type") == "reply"
        )
        assert _has(seen, "reply", text="Immediate answer.")
        assert started.wait(1) and not cancelled.is_set()
    assert cancelled.is_set() and closed_during_summary == [False]
