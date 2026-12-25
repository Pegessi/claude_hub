"""Channel/sender dispatch contracts, without live Feishu or native provider I/O."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from claude_hub.api import agent_stream as stream_api
from claude_hub.api import feishu_bot as bot_api
from claude_hub.api.agent_stream import ExternalDispatchRetired
from claude_hub.api.routes.agent_stream import messages as messages_api
from claude_hub.api.routes.feishu_bot import chat_gate
from claude_hub.api.routes.feishu_bot.message_dispatch import FeishuMessageTimeRejected
from claude_hub.api.routes.feishu_bot.queueing import TabDispatchItem, TabDispatchQueue
from claude_hub.services import dot
from claude_hub.services.agent_stream.native import ProviderSession
from claude_hub.services.agent_stream.runtime.values import NativeSteerUnavailable
from claude_hub.services.agent_stream.turn_source import (
    FEISHU_PROVIDER_TEXT_FORMAT_V3,
    format_feishu_provider_text_v1,
    format_feishu_provider_text_v2,
    format_feishu_provider_text_v3,
    is_feishu_provider_text,
    provider_text_for_stored_turn,
)
from claude_hub.services.feishu_bot import (
    FeishuBotClient,
    FeishuBotConfig,
    FeishuMessageEvent,
    FeishuMessageTimeStatus,
)
from claude_hub.services.feishu_bot_pool import BotBinding, EffectiveBot, OwnerIdentity, turn_id_for


class DispatchHarness:
    def __init__(self) -> None:
        self.effective = EffectiveBot(
            bot_id="bot",
            app_id="app",
            config=FeishuBotConfig(app_id="app", app_secret="test"),
            revision=3,
            generation=2,
            feishu_name="Test Bot",
            feishu_avatar_url=None,
            feishu_open_id="bot-open-id",
        )
        self.binding = BotBinding(
            pairing_id="pair-a",
            bot_id="bot",
            owner=OwnerIdentity("owner", "", "local"),
            tab_id="tab",
            workspace_id=None,
            sender_open_id="pairing-owner",
            chat_id="room-a",
            created_at=1,
            generation=2,
            chat_type="group",
            chat_name="研发群",
        )
        self.client = Mock(spec=FeishuBotClient)
        self.submitted: list[dict[str, Any]] = []
        self.reply = AsyncMock(return_value=True)
        self.blocked: set[str] = set()
        self.completions: dict[str, asyncio.Future[str]] = {}
        self.started: asyncio.Queue[str] = asyncio.Queue()
        self.stop = AsyncMock(side_effect=self.cancel_turn)

    def reserve(
        self,
        message: str,
        *,
        sender: str = "alice",
        binding: BotBinding | None = None,
        thread: str | None = "topic",
        effective: EffectiveBot | None = None,
        event_chat_id: str | None = None,
        event_chat_type: str | None = None,
    ) -> TabDispatchItem:
        binding = binding or self.binding
        effective = effective or self.effective
        return bot_api._reserve_tab_dispatch(
            "tab",
            bot_id=effective.bot_id,
            effective=effective,
            binding=binding,
            client=self.client,
            event=FeishuMessageEvent(
                event_id=f"ev-{message}",
                message_id=message,
                app_id=effective.app_id,
                sender_open_id=sender,
                chat_id=event_chat_id or binding.chat_id,
                text=message,
                message_created_at_ms=2000,
                chat_type=event_chat_type or binding.chat_type,
                thread_id=thread,
            ),
        )

    async def dispatch(
        self,
        tab_id: str,
        text: str,
        turn_id: str,
        *,
        admission_guard: Any,
        visible_text: str,
        turn_metadata: dict[str, Any],
        **kwargs: Any,
    ) -> str:
        async with admission_guard():
            self.submitted.append(
                {"text": text, "visible": visible_text, "metadata": turn_metadata}
            )
        message = turn_metadata["feishu"]["message_id"]
        if message in self.blocked:
            self.completions[turn_id] = asyncio.get_running_loop().create_future()
        self.started.put_nowait(message)
        if message in self.blocked:
            return await self.completions[turn_id]
        return f"answer-{message}"

    async def cancel_turn(self, session: Any, *, expected_turn_id: str) -> bool:
        future = self.completions[expected_turn_id]
        if future.done():
            return False
        future.set_exception(RuntimeError("provider turn stopped"))
        return True

    async def run(self, item: TabDispatchItem, queue: TabDispatchQueue) -> str:
        assert queue.processor is item, "batch dispatch must respect FIFO promotion"
        return await asyncio.wait_for(bot_api._dispatch_tab_batch("tab", queue, item), timeout=2)

    async def wait_started(self, message: str) -> None:
        assert await asyncio.wait_for(self.started.get(), timeout=2) == message


@pytest.fixture
def dispatch(monkeypatch: pytest.MonkeyPatch) -> DispatchHarness:
    harness = DispatchHarness()
    monkeypatch.setattr(bot_api, "_tab_dispatch_queues", {})
    monkeypatch.setattr(bot_api, "_bot_gates", {})
    monkeypatch.setattr(bot_api, "_MESSAGE_COALESCE_QUIET_SECONDS", 0.001)
    monkeypatch.setattr(bot_api, "_MESSAGE_COALESCE_MAX_WAIT_SECONDS", 0.004)
    monkeypatch.setattr(
        bot_api._message_dispatcher, "_validate_binding_dispatch", lambda *args: None
    )
    monkeypatch.setattr(bot_api, "_event_attachments", AsyncMock(return_value=([], 0, [])))
    monkeypatch.setattr(bot_api, "_reply_if_current", harness.reply)
    monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", harness.dispatch)
    monkeypatch.setattr(messages_api, "get_inbox", lambda: SimpleNamespace(questions={}))
    monkeypatch.setattr(
        dot, "get_dot_service", lambda: SimpleNamespace(is_dot_tab=lambda tab: True)
    )
    monkeypatch.setattr(stream_api, "_terminal_tab_session_or_404", lambda tab: object())
    monkeypatch.setattr(
        stream_api, "_get_tab_tailer_manager", lambda: SimpleNamespace(cancel_turn=harness.stop)
    )
    return harness


async def test_different_senders_in_one_topic_never_merge_or_share_followup(dispatch):
    first = dispatch.reserve("a1")
    second = dispatch.reserve("b1", sender="bob")
    third = dispatch.reserve("a2")
    queue = bot_api._tab_dispatch_queues["tab"]
    for item in (first, second, third):
        assert await dispatch.run(item, queue) == "completed"
    assert [call["metadata"]["feishu_message_ids"] for call in dispatch.submitted] == [
        ["a1"],
        ["b1"],
        ["a2"],
    ]
    assert [call["metadata"]["feishu_followup"] for call in dispatch.submitted] == [
        False,
        False,
        True,
    ]
    assert [call.args[1].message_id for call in dispatch.reply.await_args_list] == [
        "a1",
        "b1",
        "a2",
    ]
    dispatch.stop.assert_not_awaited()


async def test_same_sender_same_channel_coalesces_and_replies_once(dispatch):
    first = dispatch.reserve("a1")
    second = dispatch.reserve("a2")
    queue = bot_api._tab_dispatch_queues["tab"]
    assert await dispatch.run(first, queue) == "completed"
    assert second.outcome.result() == "completed"
    assert dispatch.submitted[0]["visible"] == (
        "用户在短时间内连续发送了以下消息，请作为一次请求统一处理：\n\n[消息 1]\na1\n\n[消息 2]\na2"
    )
    assert dispatch.submitted[0]["metadata"]["feishu_message_ids"] == ["a1", "a2"]
    dispatch.reply.assert_awaited_once()
    assert dispatch.reply.await_args.args[1].message_id == "a2"


@pytest.mark.parametrize(
    "boundary",
    ["room", "pairing", "type", "topic", "bot", "generation", "transport_revision"],
)
async def test_channel_and_version_boundaries_neither_coalesce_nor_interrupt(dispatch, boundary):
    binding = dispatch.binding
    effective = dispatch.effective
    thread = "topic"
    if boundary == "room":
        binding = replace(binding, chat_id="room-b", pairing_id="pair-b")
    elif boundary == "pairing":
        binding = replace(binding, pairing_id="rebound")
    elif boundary == "type":
        binding = replace(binding, chat_type="p2p")
    elif boundary == "topic":
        thread = "another-topic"
    elif boundary == "bot":
        effective = replace(effective, bot_id="another-bot")
        binding = replace(binding, bot_id=effective.bot_id)
    elif boundary == "generation":
        effective = replace(effective, generation=3)
    else:
        effective = replace(effective, transport_revision=4)
    dispatch.blocked.add("first")
    first = dispatch.reserve("first")
    queue = bot_api._tab_dispatch_queues["tab"]
    running = asyncio.create_task(dispatch.run(first, queue))
    await dispatch.wait_started("first")
    second = dispatch.reserve("second", binding=binding, effective=effective, thread=thread)
    assert not bot_api._message_dispatcher._batch_matches(first, second)
    assert not first.superseded
    assert first.stop_task is None
    assert queue.pending == [second]
    assert not second.start.done()
    dispatch.stop.assert_not_called()
    dispatch.completions[turn_id_for("bot", "first")].set_result("answer-first")
    assert await running == "completed"
    assert await dispatch.run(second, queue) == "completed"
    assert [call["metadata"]["feishu_message_ids"] for call in dispatch.submitted] == [
        ["first"],
        ["second"],
    ]
    assert "[上一条]" not in dispatch.submitted[1]["visible"]
    assert dispatch.reply.await_count == 2


async def test_cross_channel_bursts_do_not_merge_or_jump_ahead_in_fifo(dispatch):
    first = dispatch.reserve("a1")
    other = dispatch.reserve(
        "b1", binding=replace(dispatch.binding, chat_id="room-b", pairing_id="pair-b")
    )
    latest = dispatch.reserve("a2")
    queue = bot_api._tab_dispatch_queues["tab"]
    for item in (first, other, latest):
        assert await dispatch.run(item, queue) == "completed"
    assert [call["metadata"]["feishu_message_ids"] for call in dispatch.submitted] == [
        ["a1"],
        ["b1"],
        ["a2"],
    ]
    assert dispatch.submitted[1]["visible"] == "b1"
    assert [call.args[1].chat_id for call in dispatch.reply.await_args_list] == [
        "room-a",
        "room-b",
        "room-a",
    ]


async def test_late_stop_of_completed_answer_does_not_discard_other_channel_text(dispatch):
    dispatch.blocked.add("a1")
    stop_started = asyncio.Event()
    release_stop = asyncio.Event()

    async def late_stop(session, *, expected_turn_id):
        stop_started.set()
        await release_stop.wait()
        return True

    dispatch.stop.side_effect = late_stop
    first = dispatch.reserve("a1")
    queue = bot_api._tab_dispatch_queues["tab"]
    running = asyncio.create_task(dispatch.run(first, queue))
    await dispatch.wait_started("a1")
    other = dispatch.reserve(
        "b2", binding=replace(dispatch.binding, chat_id="room-b", pairing_id="pair-b")
    )
    queue.interrupted_text[other.channel_key] = "b1"
    latest = dispatch.reserve("a2")
    await asyncio.wait_for(stop_started.wait(), timeout=2)
    dispatch.completions[turn_id_for("bot", "a1")].set_result("answer-a1")
    # The native answer won the race; the stop result arrives afterwards.
    await asyncio.sleep(0)
    release_stop.set()
    assert await running == "completed"
    assert dict(queue.interrupted_text) == {other.channel_key: "b1"}
    assert await dispatch.run(other, queue) == "completed"
    assert "[上一条]\nb1" in dispatch.submitted[1]["visible"]
    assert await dispatch.run(latest, queue) == "completed"
    assert "[上一条]" not in dispatch.submitted[2]["visible"]
    assert dispatch.reply.await_count == 3
    assert not queue.interrupted_text


@pytest.mark.parametrize("sender", ["alice", "bob"])
async def test_same_channel_supersedes_even_when_sender_changes(dispatch, sender):
    dispatch.blocked.add("a1")
    first = dispatch.reserve("a1")
    queue = bot_api._tab_dispatch_queues["tab"]
    running = asyncio.create_task(dispatch.run(first, queue))
    await dispatch.wait_started("a1")
    second = dispatch.reserve("a2", sender=sender)
    assert await running == "superseded"
    assert queue.interrupted_text[first.channel_key] == "a1"
    assert await dispatch.run(second, queue) == "completed"
    assert dispatch.submitted[1]["visible"] == (
        "你回复用户上一条消息时，用户又发来了新消息，上一次回复已停止、未发出。"
        "请结合两者给出一个回复：\n\n[上一条]\na1\n\n[新消息 1]\na2"
    )
    dispatch.stop.assert_awaited_once()
    dispatch.reply.assert_awaited_once()
    assert dispatch.reply.await_args.args[1].message_id == "a2"
    assert not queue.interrupted_text


@pytest.mark.parametrize("stop_succeeds", [True, False])
async def test_a1_b1_a2_keeps_fifo_and_channel_scoped_carryover(dispatch, stop_succeeds):
    dispatch.blocked.add("a1")
    if not stop_succeeds:
        dispatch.stop.side_effect = None
        dispatch.stop.return_value = False
    first = dispatch.reserve("a1")
    queue = bot_api._tab_dispatch_queues["tab"]
    running = asyncio.create_task(dispatch.run(first, queue))
    await dispatch.wait_started("a1")
    other = dispatch.reserve(
        "b1", binding=replace(dispatch.binding, chat_id="room-b", pairing_id="pair-b")
    )
    dispatch.stop.assert_not_called()
    latest = dispatch.reserve("a2")
    assert queue.pending == [other, latest]
    assert first.stop_task is not None
    assert await first.stop_task is stop_succeeds
    if not stop_succeeds:
        dispatch.completions[turn_id_for("bot", "a1")].set_result("answer-a1")
    assert await running == ("superseded" if stop_succeeds else "completed")
    assert await dispatch.run(other, queue) == "completed"
    assert dispatch.submitted[1]["visible"] == "b1"
    assert (first.channel_key in queue.interrupted_text) is stop_succeeds
    assert await dispatch.run(latest, queue) == "completed"
    assert ("[上一条]\na1" in dispatch.submitted[2]["visible"]) is stop_succeeds
    assert [call["metadata"]["feishu"]["message_id"] for call in dispatch.submitted] == [
        "a1",
        "b1",
        "a2",
    ]
    assert dispatch.reply.await_count == (2 if stop_succeeds else 3)
    assert not queue.interrupted_text


async def test_two_channels_can_each_retain_stopped_text(dispatch):
    dispatch.blocked.update({"a1", "b1"})
    first = dispatch.reserve("a1")
    queue = bot_api._tab_dispatch_queues["tab"]
    running_a = asyncio.create_task(dispatch.run(first, queue))
    await dispatch.wait_started("a1")
    binding_b = replace(dispatch.binding, chat_id="room-b", pairing_id="pair-b")
    other = dispatch.reserve("b1", binding=binding_b)
    latest_a = dispatch.reserve("a2")
    assert await running_a == "superseded"
    running_b = asyncio.create_task(dispatch.run(other, queue))
    await dispatch.wait_started("b1")
    latest_b = dispatch.reserve("b2", binding=binding_b)
    assert await running_b == "superseded"
    assert dict(queue.interrupted_text) == {first.channel_key: "a1", other.channel_key: "b1"}
    assert await dispatch.run(latest_a, queue) == "completed"
    assert "[上一条]\na1" in dispatch.submitted[2]["visible"]
    assert dict(queue.interrupted_text) == {other.channel_key: "b1"}
    assert await dispatch.run(latest_b, queue) == "completed"
    assert "[上一条]\nb1" in dispatch.submitted[3]["visible"]
    assert "a1" not in dispatch.submitted[3]["visible"]
    assert not queue.interrupted_text


@pytest.mark.parametrize(
    "failure,expected_status",
    [
        ("admission_retired", "retired"),
        ("time_rejected", "pre_dispatch_rejected"),
        ("http_rejected", "failed"),
        ("cancelled_before_handoff", "retired"),
    ],
)
async def test_carryover_survives_unsubmitted_batch_and_reaches_later_arrival(
    dispatch: DispatchHarness,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    expected_status: str,
) -> None:
    """When A2 fails or retires before native handoff with no A3 queued yet,
    the stopped words from A1 must survive both the failed admission and the
    idle queue cleanup so an A3 arriving later still answers A1 + A3."""

    dispatch.blocked.add("a1")
    first = dispatch.reserve("a1")
    queue = bot_api._tab_dispatch_queues["tab"]
    running_a1 = asyncio.create_task(dispatch.run(first, queue))
    await dispatch.wait_started("a1")
    second = dispatch.reserve("a2")
    assert await running_a1 == "superseded"
    assert dict(queue.interrupted_text) == {first.channel_key: "a1"}

    if failure == "cancelled_before_handoff":
        monkeypatch.setattr(
            bot_api._message_dispatcher.bindings,
            "event_attachments",
            AsyncMock(side_effect=asyncio.CancelledError()),
        )
    else:

        def fail_admission(*_args: Any) -> None:
            if failure == "admission_retired":
                raise ExternalDispatchRetired(turn_id_for("bot", "a2"))
            if failure == "time_rejected":
                raise FeishuMessageTimeRejected(FeishuMessageTimeStatus.MESSAGE_BEFORE_BINDING)
            raise HTTPException(
                status_code=409,
                detail="busy",
                headers={"X-Claude-Hub-Error-Reason": "chat_busy"},
            )

        monkeypatch.setattr(
            bot_api._message_dispatcher, "_validate_binding_dispatch", fail_admission
        )

    assert await dispatch.run(second, queue) == expected_status
    # Only a1 was ever submitted to the native bridge; a2 never reached it.
    assert [call["metadata"]["feishu_message_ids"] for call in dispatch.submitted] == [["a1"]]
    assert queue.pending == []
    assert queue.active == []
    assert dict(queue.interrupted_text) == {first.channel_key: "a1"}
    assert bot_api._tab_dispatch_queues.get("tab") is queue

    # Restore normal admission; A3 arrives AFTER A2 has already retired/failed.
    monkeypatch.setattr(
        bot_api._message_dispatcher, "_validate_binding_dispatch", lambda *_args: None
    )
    monkeypatch.setattr(
        bot_api._message_dispatcher.bindings,
        "event_attachments",
        AsyncMock(return_value=([], 0, [])),
    )
    third = dispatch.reserve("a3")
    assert await dispatch.run(third, queue) == "completed"
    assert [call["metadata"]["feishu_message_ids"] for call in dispatch.submitted] == [
        ["a1"],
        ["a3"],
    ]
    assert "[上一条]\na1" in dispatch.submitted[1]["visible"]
    assert "[新消息 1]\na3" in dispatch.submitted[1]["visible"]
    assert not queue.interrupted_text
    assert bot_api._tab_dispatch_queues == {}


async def test_cancelled_leader_empty_batch_retires_cleanly_and_preserves_carryover(
    dispatch: DispatchHarness,
) -> None:
    """When a batch leader is cancelled before collection so _collect_tab_dispatch_batch
    returns no candidates, _dispatch_tab_batch must return 'retired' without
    UnboundLocalError and leave any existing carryover intact."""

    dispatch.blocked.add("a1")
    first = dispatch.reserve("a1")
    queue = bot_api._tab_dispatch_queues["tab"]
    running_a1 = asyncio.create_task(dispatch.run(first, queue))
    await dispatch.wait_started("a1")
    second = dispatch.reserve("a2")
    assert await running_a1 == "superseded"
    assert dict(queue.interrupted_text) == {first.channel_key: "a1"}

    # Cancel the promoted leader before _collect_tab_dispatch_batch claims it.
    second.cancelled = True
    queue.changed.set()
    assert await dispatch.run(second, queue) == "retired"
    assert [call["metadata"]["feishu_message_ids"] for call in dispatch.submitted] == [["a1"]]
    assert dict(queue.interrupted_text) == {first.channel_key: "a1"}
    assert bot_api._tab_dispatch_queues.get("tab") is queue

    third = dispatch.reserve("a3")
    assert await dispatch.run(third, queue) == "completed"
    assert "[上一条]\na1" in dispatch.submitted[1]["visible"]
    assert "[新消息 1]\na3" in dispatch.submitted[1]["visible"]
    assert not queue.interrupted_text
    assert bot_api._tab_dispatch_queues == {}


async def test_sibling_rename_or_revision_bump_preserves_interruption_and_carryover(
    dispatch: DispatchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Administrative CAS revision bumps (Bot rename, sibling channel bind/release)
    between two messages of the same channel must not change channel_key: A2 still
    interrupts A1, and if A2 retires before handoff, A3 at yet another revision
    still inherits A1's stopped carryover text."""

    dispatch.blocked.add("a1")
    first = dispatch.reserve("a1", effective=replace(dispatch.effective, revision=3))
    queue = bot_api._tab_dispatch_queues["tab"]
    running_a1 = asyncio.create_task(dispatch.run(first, queue))
    await dispatch.wait_started("a1")

    # Sibling rename / bind advances revision from 3 -> 4 before A2 arrives.
    second = dispatch.reserve("a2", effective=replace(dispatch.effective, revision=4))
    assert second.channel_key == first.channel_key
    assert first.superseded
    assert await running_a1 == "superseded"
    assert dict(queue.interrupted_text) == {first.channel_key: "a1"}

    # Make A2 retire before handoff, then advance revision again (4 -> 5) before A3.
    monkeypatch.setattr(
        bot_api._message_dispatcher,
        "_validate_binding_dispatch",
        lambda *_args: (_ for _ in ()).throw(ExternalDispatchRetired(turn_id_for("bot", "a2"))),
    )
    assert await dispatch.run(second, queue) == "retired"
    assert dict(queue.interrupted_text) == {first.channel_key: "a1"}

    monkeypatch.setattr(
        bot_api._message_dispatcher, "_validate_binding_dispatch", lambda *_args: None
    )
    third = dispatch.reserve("a3", effective=replace(dispatch.effective, revision=5))
    fourth = dispatch.reserve("a4", effective=replace(dispatch.effective, revision=6))
    assert third.channel_key == first.channel_key == fourth.channel_key
    assert await dispatch.run(third, queue) == "completed"
    assert fourth.outcome.result() == "completed"
    assert "[上一条]\na1" in dispatch.submitted[1]["visible"]
    assert "[新消息 1]\na3" in dispatch.submitted[1]["visible"]
    assert "[新消息 2]\na4" in dispatch.submitted[1]["visible"]
    assert not queue.interrupted_text
    assert bot_api._tab_dispatch_queues == {}


@pytest.mark.parametrize("running", [False, True], ids=["coalescing", "active"])
async def test_legacy_dm_binding_keeps_two_root_group_events_separate(dispatch, running):
    legacy = replace(dispatch.binding, chat_type="p2p", chat_id="dm", chat_name="Private DM")
    if running:
        dispatch.blocked.add("g1")
    first = dispatch.reserve(
        "g1", binding=legacy, event_chat_id="group-a", event_chat_type="group", thread=None
    )
    queue = bot_api._tab_dispatch_queues["tab"]
    task = None
    if running:
        task = asyncio.create_task(dispatch.run(first, queue))
        await dispatch.wait_started("g1")
    other = dispatch.reserve(
        "g2", binding=legacy, event_chat_id="group-b", event_chat_type="group", thread=None
    )
    assert first.channel_key != other.channel_key
    assert not bot_api._message_dispatcher._batch_matches(first, other)
    dispatch.stop.assert_not_called()
    assert first.stop_task is None
    if task is not None:
        dispatch.completions[turn_id_for("bot", "g1")].set_result("answer-g1")
        assert await task == "completed"
    else:
        assert await dispatch.run(first, queue) == "completed"
    assert await dispatch.run(other, queue) == "completed"
    assert [call["metadata"]["feishu_message_ids"] for call in dispatch.submitted] == [
        ["g1"],
        ["g2"],
    ]
    for call, chat_id in zip(dispatch.submitted, ("group-a", "group-b")):
        context = json.loads(call["text"].splitlines()[0].split(": ", 1)[1])
        assert context["chat_type"] == "group"
        assert context["chat_id"] == chat_id
        assert context["thread_id"] is None
        assert "chat_name" not in context
        assert "Private DM" not in call["text"]
        assert provider_text_for_stored_turn(call["visible"], call["metadata"]) == call["text"]


async def test_consecutive_user_messages_during_background_turn_preemption_do_not_drop_or_reject(
    dispatch: DispatchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a1 is inside _admit_batch_dispatch preempting a background scheduled turn
    (so its own turn_id is not yet the active turn) and a2 arrives from the same
    user on Dot, _stop_superseded_answer must wait for a1's native handoff before
    calling cancel_turn(expected_turn_id=turn_id_for(a1)), then coalesce [上一条] a1 + a2
    into a single response without any busy rejection reply."""

    in_preemption = asyncio.Event()
    release_preemption = asyncio.Event()
    active_turn: dict[str, str | None] = {"id": "scheduled-bg-1"}

    async def slow_preempt_dispatch(
        tab_id: str,
        text: str,
        turn_id: str,
        *,
        admission_guard: Any,
        visible_text: str,
        turn_metadata: dict[str, Any],
        **kwargs: Any,
    ) -> str:
        message = turn_metadata["feishu"]["message_id"]
        async with admission_guard():
            if message == "a1":
                in_preemption.set()
                await release_preemption.wait()
            active_turn["id"] = turn_id
            dispatch.submitted.append(
                {"text": text, "visible": visible_text, "metadata": turn_metadata}
            )
            if message in dispatch.blocked:
                dispatch.completions[turn_id] = asyncio.get_running_loop().create_future()
        dispatch.started.put_nowait(message)
        if message in dispatch.blocked:
            return await dispatch.completions[turn_id]
        return f"answer-{message}"

    async def cancel_only_if_active(session: Any, *, expected_turn_id: str) -> bool:
        if active_turn["id"] != expected_turn_id:
            return False
        future = dispatch.completions.get(expected_turn_id)
        if future is None or future.done():
            return False
        active_turn["id"] = None
        future.set_exception(RuntimeError("provider turn stopped"))
        return True

    dispatch.blocked.add("a1")
    dispatch.stop.side_effect = cancel_only_if_active
    monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", slow_preempt_dispatch)

    first = dispatch.reserve("a1")
    queue = bot_api._tab_dispatch_queues["tab"]
    assert bot_api.feishu_dispatch_in_progress("tab")
    running_a1 = asyncio.create_task(dispatch.run(first, queue))
    await asyncio.wait_for(in_preemption.wait(), timeout=2)

    # a2 arrives while a1 is still preempting the background turn inside admission_guard.
    second = dispatch.reserve("a2")
    assert first.superseded
    assert first.stop_task is not None
    await asyncio.sleep(0)
    assert not first.stop_task.done(), "stop_task must wait for a1 native handoff to complete"

    release_preemption.set()
    assert await running_a1 == "superseded"
    assert await first.stop_task is True
    assert dict(queue.interrupted_text) == {first.channel_key: "a1"}

    assert await dispatch.run(second, queue) == "completed"
    assert "[上一条]\na1" in dispatch.submitted[1]["visible"]
    assert "[新消息 1]\na2" in dispatch.submitted[1]["visible"]
    dispatch.reply.assert_awaited_once()
    assert dispatch.reply.await_args is not None
    assert dispatch.reply.await_args.args[1].message_id == "a2"
    assert "正在处理其他消息" not in dispatch.reply.await_args.args[3]
    assert not bot_api.feishu_dispatch_in_progress("tab")


async def test_atomic_send_lock_preempts_in_flight_background_turn_for_feishu_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if a background scheduled/wake turn starts in the window right before
    tailer.send_message acquires _send_lock, InputMixin.send_message atomically cancels
    the background turn (await_teardown=True) for an incoming Feishu user message
    instead of raising 'a turn is already in flight' (409 chat_busy), while still
    rejecting concurrent user-vs-user sends without steer."""
    from datetime import datetime

    from claude_hub.models import AgentType, ChatMode, ExecutionTarget, SessionKind
    from claude_hub.services import goal_run, ttyd_manager, workspace_manager
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.agent_stream.native import ProviderSession
    from claude_hub.services.goal_run.controller import GoalRunController
    from claude_hub.services.goal_run.store import GoalRunStore

    class InMemoryTransport(ProviderSession):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.sent: list[str] = []
            self.cancelled_count = 0

        def _build_command(self) -> list[str]:
            return []

        async def _send_text(self, text: str) -> None:
            pass

        async def send_message(self, text: str, images: list[bytes]) -> None:
            self.sent.append(text)
            await super().send_message(text, images)

        async def cancel_active_turn(self) -> None:
            self.cancelled_count += 1
            await super().cancel_active_turn()

    monkeypatch.setattr(stream_api, "_tab_tailer_manager", None)
    monkeypatch.setattr(stream_api, "_native_input_shutting_down", False)
    monkeypatch.setattr(workspace_manager, "sessions", {})
    monkeypatch.setattr(workspace_manager, "scheduled_task_runs", {})
    monkeypatch.setattr(
        goal_run,
        "goal_run_controller",
        GoalRunController(GoalRunStore(tmp_path / "goals.json")),
    )
    monkeypatch.setattr(goal_run, "_tab_admission_locks", {})
    tab = SimpleNamespace(
        id="atomic-tab",
        name="Chat",
        cwd=str(tmp_path),
        env={},
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        chat_mode=ChatMode.DEFAULT,
        target=ExecutionTarget.LOCAL,
        remote_cwd=None,
        remote_profile_id=None,
        remote_reconnect=True,
        solo_mode=True,
        cursor_transport="native",
        cursor_data_dir=None,
        cursor_cli_version=None,
        cursor_transcript_path=None,
        cursor_transcript_schema=None,
        agent_session_id="conv-atomic",
        agent_session_id_verified=True,
        archived=False,
        workspace_id=None,
        workspace_role=None,
        managed_session_id=None,
        created_at=datetime.now(),
    )
    monkeypatch.setattr(ttyd_manager, "get_tab", lambda tid: tab if tid == tab.id else None)
    transports: list[InMemoryTransport] = []

    def make_transport(*args: Any, **kwargs: Any) -> InMemoryTransport:
        t = InMemoryTransport(*args, **kwargs)
        transports.append(t)
        return t

    monkeypatch.setattr(tailer_module, "create_native_session", make_transport)
    session = stream_api._terminal_tab_session_or_404(tab.id)
    manager = stream_api._get_tab_tailer_manager()
    try:
        # 1. Start a background scheduled turn.
        await manager.send_message(
            session,
            "[Scheduled Task: Disk 90% alert]",
            [],
            "scheduled-run-1",
            turn_metadata={"origin": "scheduled_task", "yields_to_user": True},
        )
        assert await manager.active_turn_id(session) == "scheduled-run-1"
        assert transports[0].turn_in_flight

        # 2. Directly send a Feishu user turn without calling preempt_background_turn first
        # (simulating the race where the background turn started just before _send_lock).
        await manager.send_message(
            session,
            "user feishu question",
            [],
            "feishu:msg-1",
            turn_metadata={"origin": "feishu"},
        )
        assert transports[0].cancelled_count == 1
        assert await manager.active_turn_id(session) == "feishu:msg-1"
        assert transports[0].sent == ["[Scheduled Task: Disk 90% alert]", "user feishu question"]

        # 3. While the user turn is active, a second non-steer send must still raise busy.
        with pytest.raises(RuntimeError, match="turn is already in flight"):
            await manager.send_message(
                session,
                "concurrent user turn without steer",
                [],
                "feishu:msg-2",
                turn_metadata={"origin": "feishu"},
            )
        assert await manager.active_turn_id(session) == "feishu:msg-1"

        # 4. Ordinary authenticated CLI message (origin=hub_message, hub-message-*) must NOT
        # be treated as background or cancelled by preempt_background_turn or send_message.
        await manager.cancel_turn(session, expected_turn_id="feishu:msg-1")
        await manager.send_message(
            session,
            "[Dot wake] ordinary CLI message that happens to start with Dot prefix",
            [],
            "hub-message-cli-1",
            turn_metadata={
                "origin": "hub_message",
                "hub_message": {"message_id": "cli-1", "actor": "local"},
            },
        )
        assert await manager.active_turn_id(session) == "hub-message-cli-1"
        from claude_hub.api.routes.agent_stream.dispatch import preempt_background_turn

        await preempt_background_turn(tab.id, session, manager)
        assert await manager.active_turn_id(session) == "hub-message-cli-1"
        with pytest.raises(RuntimeError, match="turn is already in flight"):
            await manager.send_message(
                session,
                "feishu arriving during CLI message",
                [],
                "feishu:msg-3",
                turn_metadata={"origin": "feishu"},
            )
        assert await manager.active_turn_id(session) == "hub-message-cli-1"

        # 5. Ordinary web user turn pasting "[Dot wake] ..." must NOT be treated as background.
        await manager.cancel_turn(session, expected_turn_id="hub-message-cli-1")
        await manager.send_message(
            session,
            "[Dot wake] pasted by web user",
            [],
            "4f2b8a91-0000-4000-8000-000000000001",
            turn_metadata={"origin": "web"},
        )
        await preempt_background_turn(tab.id, session, manager)
        assert await manager.active_turn_id(session) == "4f2b8a91-0000-4000-8000-000000000001"
        with pytest.raises(RuntimeError, match="turn is already in flight"):
            await manager.send_message(
                session,
                "feishu arriving during web user turn",
                [],
                "feishu:msg-4",
                turn_metadata={"origin": "feishu"},
            )
        assert await manager.active_turn_id(session) == "4f2b8a91-0000-4000-8000-000000000001"
    finally:
        await manager.stop_all()
        stream_api._tab_tailer_manager = None


async def test_scheduled_inbox_defers_while_feishu_batch_active_and_wakes_on_promotion(
    dispatch: DispatchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a Feishu batch is queued or active on a tab, scheduled chat_turn
    preparation and inbox _submit defer with a waiting status, and _promote_tab_dispatch
    wakes the inbox once the Feishu queue drains."""
    from datetime import datetime, timezone

    from claude_hub.models import AgentType, ScheduledTaskRunStatus, SessionKind
    from claude_hub.models.chat_message import ChatMessageEnvelope
    from claude_hub.services import goal_run, ttyd_manager, workspace_manager
    from claude_hub.services.chat_message_inbox import InboxError, InboxTarget

    now = datetime.now(timezone.utc)
    monkeypatch.setattr(messages_api, "_target", lambda tid: InboxTarget("inc-1", "conv-1", None))
    monkeypatch.setattr(
        stream_api,
        "_terminal_tab_session_or_404",
        lambda tid: SimpleNamespace(id=f"terminal-tab-{tid}", session_kind=SessionKind.CHAT),
    )
    run = SimpleNamespace(
        id="sched-run-defer",
        scheduled_task_id="sched-task-defer",
        tab_id="tab",
        client_turn_id="scheduled-sched-run-defer",
        status=ScheduledTaskRunStatus.QUEUED,
        waiting_reason=None,
        error=None,
        dispatch_attempts=0,
        dispatched_at=None,
        completed_at=None,
        scheduled_for=now,
        queued_at=now,
    )
    task = SimpleNamespace(
        id="sched-task-defer",
        tab_id="tab",
        enabled=True,
        run_at=None,
        last_run_at=None,
        next_run_at=now,
        agent_type=AgentType.CLAUDE,
    )
    tab = SimpleNamespace(
        id="tab",
        session_kind=SessionKind.CHAT,
        workspace_role=None,
        agent_type=AgentType.CLAUDE,
        archived=False,
        created_at=now,
        target=SimpleNamespace(value="local"),
        cwd="/tmp",
        env={},
        chat_mode=SimpleNamespace(value="default"),
        cursor_transport="native",
        agent_session_id="conv-1",
        agent_session_id_verified=True,
    )
    monkeypatch.setattr(workspace_manager, "scheduled_task_runs", {run.id: run})
    monkeypatch.setattr(workspace_manager, "scheduled_tasks", {task.id: task})
    monkeypatch.setattr(ttyd_manager, "get_tab", lambda tid: tab if tid == "tab" else None)
    monkeypatch.setattr(
        goal_run,
        "get_goal_manager",
        lambda: SimpleNamespace(
            current=lambda tid: None,
            refresh_current=AsyncMock(return_value=None),
            store=SimpleNamespace(review_steer_receipt=lambda *_: None),
        ),
    )

    envelope = ChatMessageEnvelope(
        message_id=run.id,
        call_id=run.id,
        tab_id="tab",
        turn_id=run.client_turn_id,
        state="queued",
        created_at=now,
        updated_at=now,
        status_url="",
        principal="scheduler",
        actor="scheduler",
        incarnation="inc-1",
        fingerprint=run.id,
        message="[Scheduled Task] check",
        sequence=1,
        attempts=0,
        scheduled_run_id=run.id,
        scheduled_task_id=task.id,
        turn_metadata={"origin": "scheduled_task"},
    )

    woken: list[bool] = []
    fake_inbox = SimpleNamespace(
        questions={},
        wake=lambda: woken.append(True),
        cancel_scheduled=lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(messages_api, "_inbox", fake_inbox)

    # Reserve a Feishu message so feishu_dispatch_in_progress("tab") is True.
    item = dispatch.reserve("hello")
    queue = bot_api._tab_dispatch_queues["tab"]
    assert bot_api.feishu_dispatch_in_progress("tab")

    reason = await workspace_manager._prepare_scheduled_intent(envelope)
    assert reason == "waiting for the current Chat response"

    with pytest.raises(InboxError) as exc_info:
        await messages_api._submit(envelope, lambda: None)
    assert exc_info.value.status == 409

    # Once the Feishu batch finishes and queue drains, _promote_tab_dispatch wakes the inbox.
    assert await dispatch.run(item, queue) == "completed"
    assert not bot_api.feishu_dispatch_in_progress("tab")
    assert woken, "inbox.wake() must be called when Feishu dispatch queue drains"


@pytest.mark.asyncio
async def test_feishu_turn_holds_chat_until_its_own_turn_crosses_the_boundary(dispatch):
    """Only a batch whose native handoff completed may share an idle-root boundary.

    Coalescing, queued, pre-handoff (even after ``reaction_dispatch_started``),
    in-handoff, retrying, and turn-mismatched batches still hold the lane. Only
    once every non-cancelled active item completed native handoff (and the live
    ``active_turn_id``, when known, aligns with the batch leader) does an
    ``idle_root_boundary`` release the lane.
    """
    assert not chat_gate.feishu_turn_holds_chat("tab")
    assert not chat_gate.feishu_turn_holds_chat("tab", idle_root_boundary=True)

    item = dispatch.reserve("hello")
    queue = bot_api._tab_dispatch_queues["tab"]
    leader_turn_id = turn_id_for(item.bot_id, item.event.message_id)
    assert chat_gate.feishu_turn_holds_chat("tab")
    assert chat_gate.feishu_turn_holds_chat("tab", idle_root_boundary=True)

    # Claimed by its processor and now preparing (not yet handed off).
    queue.pending.remove(item)
    queue.processor = None
    queue.active.append(item)
    assert chat_gate.feishu_turn_holds_chat("tab")
    assert chat_gate.feishu_turn_holds_chat("tab", idle_root_boundary=True)

    # reaction_dispatch_started is set before _prepare_event / attachment download
    # and must NOT release the lane ahead of native handoff.
    item.reaction_dispatch_started.set()
    assert chat_gate.feishu_turn_holds_chat("tab", idle_root_boundary=True)

    # Native bridge entered, handoff in flight (latch not yet set): still holds.
    item.native_bridge_started = True
    assert chat_gate.feishu_turn_holds_chat("tab", idle_root_boundary=True)
    item.native_handoff_pending = True
    assert chat_gate.feishu_turn_holds_chat("tab", idle_root_boundary=True)

    # Native handoff completed: only the idle-root boundary frees the lane, and
    # only when active_turn_id (if provided) aligns with the batch leader.
    item.native_handoff_done.set()
    assert chat_gate.feishu_turn_holds_chat("tab")
    assert not chat_gate.feishu_turn_holds_chat("tab", idle_root_boundary=True)
    assert not chat_gate.feishu_turn_holds_chat(
        "tab", idle_root_boundary=True, active_turn_id=leader_turn_id
    )
    assert chat_gate.feishu_turn_holds_chat(
        "tab", idle_root_boundary=True, active_turn_id="other-turn"
    )
    assert chat_gate.feishu_turn_holds_chat("tab", idle_root_boundary=True, active_turn_id=None)

    # After a chat_busy retry resets bridge/handoff flags while
    # reaction_dispatch_started and native_handoff_done remain set: holds again.
    item.native_bridge_started = False
    item.native_handoff_pending = False
    assert chat_gate.feishu_turn_holds_chat("tab", idle_root_boundary=True)

    # Restored completed handoff, then finished reaction owns the lane again.
    item.native_bridge_started = True
    item.native_handoff_pending = True
    item.reaction_finished.set()
    assert chat_gate.feishu_turn_holds_chat("tab")
    assert chat_gate.feishu_turn_holds_chat("tab", idle_root_boundary=True)

    # A cancelled batch no longer competes for the boundary.
    item.cancelled = True
    assert not chat_gate.feishu_turn_holds_chat("tab", idle_root_boundary=True)


@pytest.mark.asyncio
async def test_feishu_turn_holds_chat_coalesced_batch_and_pre_handoff_retry_lifecycle(
    dispatch: DispatchHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drive a real coalesced Feishu batch through pre-handoff, chat_busy retry, and handoff.

    - During ``_prepare_event`` / attachment downloads (after ``batch[0]`` sets
      ``reaction_dispatch_started``), ``feishu_turn_holds_chat`` MUST hold.
    - During a ``chat_busy`` retry (where ``batch[0].reaction_dispatch_started``
      stays set), ``feishu_turn_holds_chat`` MUST hold.
    - Once native handoff completes for the coalesced batch (``batch[1:]`` never
      have ``reaction_dispatch_started`` set), ``feishu_turn_holds_chat`` MUST
      release when ``active_turn_id`` matches ``batch[0]`` and hold otherwise.
    - A non-``chat_busy`` handoff failure clears ``native_handoff_pending`` so
      it still holds while posting its error reply.
    """
    monkeypatch.setattr(chat_gate, "CHAT_QUEUE_RETRY_PAUSE_SECONDS", 0.0)
    monkeypatch.setattr(bot_api, "_MESSAGE_COALESCE_QUIET_SECONDS", 0.02)
    monkeypatch.setattr(bot_api, "_MESSAGE_COALESCE_MAX_WAIT_SECONDS", 0.05)

    observations: dict[str, bool] = {}
    first = dispatch.reserve("part-1")
    second = dispatch.reserve("part-2")
    queue = bot_api._tab_dispatch_queues["tab"]
    leader_turn_id = turn_id_for(first.bot_id, first.event.message_id)
    follower_turn_id = turn_id_for(second.bot_id, second.event.message_id)

    orig_prepare = bot_api._message_dispatcher._prepare_event

    async def spy_prepare(client: Any, event: Any) -> Any:
        if "during_prepare" not in observations:
            assert first.reaction_dispatch_started.is_set()
            assert not second.reaction_dispatch_started.is_set()
            observations["during_prepare"] = chat_gate.feishu_turn_holds_chat(
                "tab", idle_root_boundary=True, active_turn_id=leader_turn_id
            )
        return await orig_prepare(client, event)

    monkeypatch.setattr(bot_api._message_dispatcher, "_prepare_event", spy_prepare)

    wait_calls = 0

    async def spy_wait_ready(_tab_id: str, _timeout: float, *, on_wait: Any = None) -> Any:
        nonlocal wait_calls
        wait_calls += 1
        if wait_calls == 2:
            # Second wait is after 409 chat_busy retry reset.
            assert first.reaction_dispatch_started.is_set()
            observations["during_retry_wait"] = chat_gate.feishu_turn_holds_chat(
                "tab", idle_root_boundary=True, active_turn_id=leader_turn_id
            )
        return chat_gate.TabDispatchReadiness.IDLE

    monkeypatch.setattr(chat_gate, "wait_tab_dispatch_ready", spy_wait_ready)

    attempt = 0

    async def flaky_dispatch(
        tab_id: str,
        text: str,
        turn_id: str,
        *,
        admission_guard: Any,
        visible_text: str,
        turn_metadata: dict[str, Any],
        **kwargs: Any,
    ) -> str:
        nonlocal attempt
        attempt += 1
        assert turn_id == leader_turn_id
        observations[f"before_guard_{attempt}"] = chat_gate.feishu_turn_holds_chat(
            "tab", idle_root_boundary=True, active_turn_id=leader_turn_id
        )
        async with admission_guard():
            observations[f"inside_guard_{attempt}"] = chat_gate.feishu_turn_holds_chat(
                "tab", idle_root_boundary=True, active_turn_id=leader_turn_id
            )
            if attempt == 1:
                raise HTTPException(
                    status_code=409,
                    detail="open tree busy",
                    headers={stream_api.CHAT_ERROR_REASON_HEADER: "chat_busy"},
                )
        # Native handoff succeeded for BOTH coalesced items; batch[1] still has
        # reaction_dispatch_started unset, yet the lane must release cleanly.
        assert not second.reaction_dispatch_started.is_set()
        observations["after_handoff_no_boundary"] = chat_gate.feishu_turn_holds_chat(
            "tab", idle_root_boundary=False
        )
        observations["after_handoff_leader"] = chat_gate.feishu_turn_holds_chat(
            "tab", idle_root_boundary=True, active_turn_id=leader_turn_id
        )
        observations["after_handoff_follower_mismatch"] = chat_gate.feishu_turn_holds_chat(
            "tab", idle_root_boundary=True, active_turn_id=follower_turn_id
        )
        observations["after_handoff_other_mismatch"] = chat_gate.feishu_turn_holds_chat(
            "tab", idle_root_boundary=True, active_turn_id="other-turn"
        )
        return "coalesced-answer"

    monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", flaky_dispatch)

    status = await dispatch.run(first, queue)
    assert status == "completed"
    assert attempt == 2
    assert wait_calls == 2
    assert observations == {
        "during_prepare": True,
        "before_guard_1": True,
        "inside_guard_1": True,
        "during_retry_wait": True,
        "before_guard_2": True,
        "inside_guard_2": True,
        "after_handoff_no_boundary": True,
        "after_handoff_leader": False,
        "after_handoff_follower_mismatch": True,
        "after_handoff_other_mismatch": True,
    }

    # Non-chat_busy failure inside admission_guard must also keep holding while
    # the error reply is posted (native_handoff_pending cleared on failure).
    err_item = dispatch.reserve("fail-503")
    err_queue = bot_api._tab_dispatch_queues["tab"]
    err_turn_id = turn_id_for(err_item.bot_id, err_item.event.message_id)
    held_during_error_reply: list[bool] = []

    async def fail_503_dispatch(_tab_id, _text, _turn_id, *, admission_guard, **_kwargs):
        async with admission_guard():
            raise HTTPException(status_code=503, detail="transport down")

    async def spy_error_reply(*_args, **_kwargs) -> bool:
        held_during_error_reply.append(
            chat_gate.feishu_turn_holds_chat(
                "tab", idle_root_boundary=True, active_turn_id=err_turn_id
            )
        )
        return True

    monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", fail_503_dispatch)
    monkeypatch.setattr(bot_api, "_reply_if_current", spy_error_reply)
    assert await dispatch.run(err_item, err_queue) == "failed"
    assert held_during_error_reply == [True]


async def test_scheduled_turn_shares_a_feishu_turn_that_waits_on_its_children(
    dispatch: DispatchHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Feishu-originated MASO turn parked on native children releases due timers.

    Its ``dispatch_tab_chat_and_wait`` keeps the batch active for the whole tree,
    so the old gate blocked every timer for the entire sub-agent wait — before the
    inbox even reached its own idle-root boundary check. Works for both single
    and coalesced batches while still holding pre-handoff or mismatched turns.
    """
    from datetime import datetime, timezone

    from claude_hub.models import AgentType, ScheduledTaskRunStatus, SessionKind
    from claude_hub.models.chat_message import ChatMessageEnvelope
    from claude_hub.services import goal_run, ttyd_manager, workspace_manager
    from claude_hub.services.chat_message_inbox import InboxError, InboxTarget

    now = datetime.now(timezone.utc)
    monkeypatch.setattr(messages_api, "_target", lambda tid: InboxTarget("inc-1", "conv-1", None))
    boundary = {"open": True}
    live_turn: dict[str, str | None] = {"id": None}
    monkeypatch.setattr(
        stream_api,
        "_get_tab_tailer_manager",
        lambda: SimpleNamespace(
            cancel_turn=dispatch.stop,
            turn_in_flight=AsyncMock(return_value=True),
            active_turn_id=AsyncMock(side_effect=lambda session: live_turn["id"]),
            idle_root_waiting_on_subagents=AsyncMock(side_effect=lambda session: boundary["open"]),
        ),
    )
    monkeypatch.setattr(
        stream_api,
        "_terminal_tab_session_or_404",
        lambda tid: SimpleNamespace(id=f"terminal-tab-{tid}", session_kind=SessionKind.CHAT),
    )
    monkeypatch.setattr(messages_api, "ensure_chat_runtime", AsyncMock(return_value=False))
    run = SimpleNamespace(
        id="sched-run-share",
        scheduled_task_id="sched-task-share",
        tab_id="tab",
        client_turn_id="scheduled-sched-run-share",
        status=ScheduledTaskRunStatus.QUEUED,
        waiting_reason=None,
        error=None,
        dispatch_attempts=0,
        dispatched_at=None,
        completed_at=None,
        scheduled_for=now,
        queued_at=now,
    )
    task = SimpleNamespace(
        id="sched-task-share",
        tab_id="tab",
        enabled=True,
        run_at=None,
        last_run_at=None,
        next_run_at=now,
        agent_type=AgentType.CLAUDE,
    )
    tab = SimpleNamespace(
        id="tab",
        session_kind=SessionKind.CHAT,
        workspace_role=None,
        agent_type=AgentType.CLAUDE,
        archived=False,
        created_at=now,
        target=SimpleNamespace(value="local"),
        cwd="/tmp",
        env={},
        chat_mode=SimpleNamespace(value="default"),
        cursor_transport="native",
        agent_session_id="conv-1",
        agent_session_id_verified=True,
    )
    monkeypatch.setattr(workspace_manager, "scheduled_task_runs", {run.id: run})
    monkeypatch.setattr(workspace_manager, "scheduled_tasks", {task.id: task})
    monkeypatch.setattr(ttyd_manager, "get_tab", lambda tid: tab if tid == "tab" else None)
    monkeypatch.setattr(
        goal_run,
        "get_goal_manager",
        lambda: SimpleNamespace(
            current=lambda tid: None,
            refresh_current=AsyncMock(return_value=None),
            store=SimpleNamespace(review_steer_receipt=lambda *_: None),
        ),
    )
    monkeypatch.setattr(messages_api, "_inbox", SimpleNamespace(questions={}, wake=lambda: None))
    envelope = ChatMessageEnvelope(
        message_id=run.id,
        call_id=run.id,
        tab_id="tab",
        turn_id=run.client_turn_id,
        state="queued",
        created_at=now,
        updated_at=now,
        status_url="",
        principal="scheduler",
        actor="scheduler",
        incarnation="inc-1",
        fingerprint=run.id,
        message="[Scheduled Task] check",
        sequence=1,
        attempts=0,
        scheduled_run_id=run.id,
        scheduled_task_id=task.id,
        turn_metadata={"origin": "scheduled_task"},
    )

    # A coalesced batch completed native handoff and its turn waits on children.
    first = dispatch.reserve("hello")
    second = dispatch.reserve("more")
    queue = bot_api._tab_dispatch_queues["tab"]
    queue.pending.clear()
    queue.processor = None
    queue.active.extend([first, second])
    first.reaction_dispatch_started.set()
    for batch_item in (first, second):
        batch_item.native_bridge_started = True
        batch_item.native_handoff_pending = True
        batch_item.native_handoff_done.set()
    live_turn["id"] = turn_id_for(first.bot_id, first.event.message_id)
    assert bot_api.feishu_dispatch_in_progress("tab")

    assert await workspace_manager._prepare_scheduled_intent(envelope) is None
    # It reached the submit path: the runtime gate answers instead of the Feishu one.
    with pytest.raises(InboxError) as exc_info:
        await messages_api._submit(envelope, lambda: None)
    assert exc_info.value.status == 503
    assert exc_info.value.detail == "Waiting for the Chat runtime to start"

    # A mismatched active_turn_id still holds the lane.
    live_turn["id"] = "unrelated-turn"
    assert (
        await workspace_manager._prepare_scheduled_intent(envelope)
        == "waiting for the current Chat response"
    )
    live_turn["id"] = turn_id_for(first.bot_id, first.event.message_id)

    # Closed boundary still holds the lane.
    boundary["open"] = False
    assert (
        await workspace_manager._prepare_scheduled_intent(envelope)
        == "waiting for the current Chat response"
    )
    # A pre-handoff / retrying batch still holds the lane even with
    # reaction_dispatch_started set on batch[0] and boundary open.
    first.native_handoff_pending = False
    boundary["open"] = True
    assert (
        await workspace_manager._prepare_scheduled_intent(envelope)
        == "waiting for the current Chat response"
    )
    queue.active.clear()
    assert await workspace_manager._prepare_scheduled_intent(envelope) is None


async def test_v3_dispatch_metadata_reconstructs_exact_provider_text(dispatch):
    item = dispatch.reserve("hello", sender="bob")
    queue = bot_api._tab_dispatch_queues["tab"]
    assert await dispatch.run(item, queue) == "completed"
    call = dispatch.submitted[0]
    assert call["metadata"]["provider_text_format"] == FEISHU_PROVIDER_TEXT_FORMAT_V3
    assert provider_text_for_stored_turn(call["visible"], call["metadata"]) == call["text"]
    assert json.loads(call["text"].splitlines()[0].split(": ", 1)[1]) == {
        "app_id": "app",
        "chat_id": "room-a",
        "chat_name": "研发群",
        "chat_type": "group",
        "message_id": "hello",
        "sender_open_id": "bob",
        "thread_id": "topic",
    }
    assert "pairing-owner" not in call["text"]


_SOURCE = dict(
    app_id="cli-bot", chat_id="oc-chat", message_id="om-message", sender_open_id="ou-person"
)
_V2_TEXT = (
    'Claude Hub verified message source (feishu-v2): {"app_id":"cli-bot","chat_id":"oc-chat",'
    '"message_id":"om-message","sender_open_id":"ou-person"}\n'
    "Your final response will be delivered to Feishu. Write it as lightweight Markdown that "
    "can be converted reliably: use headings, lists, links, blockquotes, inline code, and "
    "fenced code blocks as needed. Avoid raw HTML, Markdown tables, or interactive cards. "
    "Do not write mentions or raw Feishu tags such as <at user_id=...>; those require a "
    "separate controlled capability.\n\n你好\nworld"
)


def test_feishu_v2_output_is_byte_identical_and_still_accepted():
    assert format_feishu_provider_text_v2("你好\nworld", **_SOURCE).encode() == _V2_TEXT.encode()
    metadata = {"origin": "feishu", "provider_text_format": "feishu-v2", "feishu": dict(_SOURCE)}
    assert provider_text_for_stored_turn("你好\nworld", metadata) == _V2_TEXT
    assert is_feishu_provider_text(_V2_TEXT)
    v1 = format_feishu_provider_text_v1("你好\nworld", **_SOURCE)
    assert is_feishu_provider_text(v1)
    assert (
        provider_text_for_stored_turn(
            "你好\nworld", {**metadata, "provider_text_format": "feishu-v1"}
        )
        == v1
    )


@pytest.mark.parametrize(
    "chat_type,chat_name,thread_id",
    [("p2p", None, None), ("group", '研发群\n"room"', "topic")],
    ids=["private", "named-topic"],
)
def test_feishu_v3_contains_room_person_and_escaped_context(chat_type, chat_name, thread_id):
    result = format_feishu_provider_text_v3(
        "你好\nworld", **_SOURCE, chat_type=chat_type, chat_name=chat_name, thread_id=thread_id
    )
    assert result.startswith("Claude Hub verified message source (feishu-v3): ")
    context = json.loads(result.splitlines()[0].split(": ", 1)[1])
    expected = {**_SOURCE, "chat_type": chat_type, "thread_id": thread_id}
    if chat_name is not None:
        expected["chat_name"] = chat_name
    assert context == expected
    assert is_feishu_provider_text(result)
    assert result.split("\n", 1)[1] == _V2_TEXT.split("\n", 1)[1]
    metadata = {"origin": "feishu", "provider_text_format": "feishu-v3", "feishu": context}
    assert provider_text_for_stored_turn("你好\nworld", metadata) == result
    assert provider_text_for_stored_turn("edited", metadata).endswith("\n\nedited")


@pytest.mark.parametrize(
    "invalid",
    [
        {},
        {"chat_type": "group"},
        {"chat_type": "unknown", "thread_id": None},
        {"chat_type": "group", "thread_id": []},
        {"chat_type": "p2p", "thread_id": None, "chat_name": 3},
    ],
    ids=["missing-room", "missing-topic", "invalid-type", "invalid-topic", "invalid-name"],
)
def test_feishu_v3_rejects_incomplete_stored_context(invalid):
    with pytest.raises(ValueError, match="channel metadata is incomplete"):
        provider_text_for_stored_turn(
            "hello",
            {
                "origin": "feishu",
                "provider_text_format": "feishu-v3",
                "feishu": {**_SOURCE, **invalid},
            },
        )


def test_feishu_v3_quote_ids_round_trip():
    result = format_feishu_provider_text_v3(
        "hello",
        **_SOURCE,
        chat_type="p2p",
        thread_id=None,
        parent_id="parent",
        root_id="root",
    )
    context = json.loads(result.splitlines()[0].split(": ", 1)[1])
    assert context["parent_id"] == "parent" and context["root_id"] == "root"
    assert (
        provider_text_for_stored_turn(
            "hello", {"origin": "feishu", "provider_text_format": "feishu-v3", "feishu": context}
        )
        == result
    )


async def test_quote_incident_survives_real_interrupt_dispatch(dispatch):
    parent = "om-parent-card"
    first_id = "om-quoted-request"
    next_id = "om-interrupt"
    dispatch.client.fetch_merged_forward_messages.return_value = [
        {
            "message_id": parent,
            "msg_type": "interactive",
            "body": {
                "content": json.dumps(
                    {
                        "header": {"title": {"content": "Card title"}},
                        "elements": [{"tag": "markdown", "content": "Card body"}],
                    }
                )
            },
        }
    ]
    dispatch.blocked.add(first_id)
    first = dispatch.reserve(first_id, event_chat_type="p2p", thread=None)
    first.event = replace(
        first.event, text="这个我没看懂.. 说清楚点", parent_id=parent, root_id=parent
    )
    queue = bot_api._tab_dispatch_queues["tab"]
    running = asyncio.create_task(dispatch.run(first, queue))
    await dispatch.wait_started(first_id)
    source = dispatch.submitted[0]
    assert source["metadata"]["feishu"]["parent_id"] == parent
    assert source["metadata"]["feishu"]["root_id"] == parent
    assert parent in source["text"] and "Card title" in source["text"]
    second = dispatch.reserve(next_id, event_chat_type="p2p", thread=None)
    assert await running == "superseded"
    assert await dispatch.run(second, queue) == "completed"
    merged = dispatch.submitted[1]["visible"]
    assert "[上一条]" in merged and "[新消息 1]" in merged
    assert parent in merged and "Card body" in merged and next_id in merged


async def test_interrupted_batch_preserves_each_quote_and_source(dispatch):
    def parent_record(parent):
        return [
            {
                "message_id": parent,
                "msg_type": "text",
                "body": {"content": json.dumps({"text": "quoted " + parent})},
            }
        ]

    dispatch.client.fetch_merged_forward_messages.side_effect = parent_record
    dispatch.blocked.add("earlier")
    first = dispatch.reserve("earlier", event_chat_type="p2p", thread=None)
    first.event = replace(first.event, parent_id="parent-earlier", root_id="root-earlier")
    queue = bot_api._tab_dispatch_queues["tab"]
    running = asyncio.create_task(dispatch.run(first, queue))
    await dispatch.wait_started("earlier")
    second = dispatch.reserve("new-one", event_chat_type="p2p", thread=None)
    second.event = replace(second.event, parent_id="parent-one", root_id="root-one")
    third = dispatch.reserve("new-two", event_chat_type="p2p", thread=None)
    third.event = replace(third.event, parent_id="parent-two", root_id="root-two")
    assert await running == "superseded"
    assert await dispatch.run(second, queue) == "completed"
    submitted = dispatch.submitted[1]
    assert all(
        x in submitted["visible"]
        for x in (
            "[上一条]",
            "[新消息 1]",
            "[新消息 2]",
            "quoted parent-earlier",
            "quoted parent-one",
            "quoted parent-two",
        )
    )
    expected = [
        {"message_id": "earlier", "parent_id": "parent-earlier", "root_id": "root-earlier"},
        {"message_id": "new-one", "parent_id": "parent-one", "root_id": "root-one"},
        {"message_id": "new-two", "parent_id": "parent-two", "root_id": "root-two"},
    ]
    assert submitted["metadata"]["feishu"]["messages"] == expected
    source = json.loads(submitted["text"].splitlines()[0].split(": ", 1)[1])
    assert source["messages"] == expected
    assert (
        provider_text_for_stored_turn(submitted["visible"], submitted["metadata"])
        == submitted["text"]
    )


async def test_repeated_interrupts_preserve_all_source_ids(dispatch):
    dispatch.client.fetch_merged_forward_messages.side_effect = lambda parent: [
        {"message_id": parent, "body": {"content": json.dumps({"text": parent})}}
    ]
    dispatch.blocked.update({"first", "second"})
    first = dispatch.reserve("first", event_chat_type="p2p", thread=None)
    first.event = replace(first.event, parent_id="parent-first", root_id="root-first")
    queue = bot_api._tab_dispatch_queues["tab"]
    running = asyncio.create_task(dispatch.run(first, queue))
    await dispatch.wait_started("first")
    second = dispatch.reserve("second", event_chat_type="p2p", thread=None)
    second.event = replace(second.event, parent_id="parent-second", root_id="root-second")
    assert await running == "superseded"
    running = asyncio.create_task(dispatch.run(second, queue))
    await dispatch.wait_started("second")
    third = dispatch.reserve("third", event_chat_type="p2p", thread=None)
    third.event = replace(third.event, parent_id="parent-third", root_id="root-third")
    assert await running == "superseded"
    assert await dispatch.run(third, queue) == "completed"
    submitted = dispatch.submitted[-1]
    sources = submitted["metadata"]["feishu"]["messages"]
    assert [entry["message_id"] for entry in sources] == ["first", "second", "third"]
    assert [entry["parent_id"] for entry in sources] == [
        "parent-first",
        "parent-second",
        "parent-third",
    ]
    assert all(
        parent in submitted["visible"]
        for parent in ("parent-first", "parent-second", "parent-third")
    )
    assert (
        provider_text_for_stored_turn(submitted["visible"], submitted["metadata"])
        == submitted["text"]
    )


class InMemoryTransport(ProviderSession):
    """A provider turn guard with no provider I/O, so turns really start and end."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.sent: list[str] = []

    def _build_command(self) -> list[str]:
        return []

    async def _send_text(self, text: str) -> None:
        pass

    async def send_message(self, text: str, images: list[bytes]) -> None:
        self.sent.append(text)
        await super().send_message(text, images)


def _native_chat_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """One real Chat tab whose turns start and end through the real turn guard."""

    from datetime import datetime

    from claude_hub.models import AgentType, ChatMode, ExecutionTarget, SessionKind
    from claude_hub.services import goal_run, ttyd_manager, workspace_manager
    from claude_hub.services.agent_stream import tailer as tailer_module
    from claude_hub.services.goal_run.controller import GoalRunController
    from claude_hub.services.goal_run.store import GoalRunStore

    monkeypatch.setattr(stream_api, "_tab_tailer_manager", None)
    monkeypatch.setattr(stream_api, "_native_input_shutting_down", False)
    monkeypatch.setattr(workspace_manager, "sessions", {})
    monkeypatch.setattr(workspace_manager, "scheduled_task_runs", {})
    monkeypatch.setattr(
        goal_run,
        "goal_run_controller",
        GoalRunController(GoalRunStore(tmp_path / "goals.json")),
    )
    monkeypatch.setattr(goal_run, "_tab_admission_locks", {})
    tab = SimpleNamespace(
        id="gate-tab",
        name="Chat",
        cwd=str(tmp_path),
        env={},
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        chat_mode=ChatMode.DEFAULT,
        target=ExecutionTarget.LOCAL,
        remote_cwd=None,
        remote_profile_id=None,
        remote_reconnect=True,
        solo_mode=True,
        cursor_transport="native",
        cursor_data_dir=None,
        cursor_cli_version=None,
        cursor_transcript_path=None,
        cursor_transcript_schema=None,
        agent_session_id="conv-gate",
        agent_session_id_verified=True,
        archived=False,
        workspace_id=None,
        workspace_role=None,
        managed_session_id=None,
        created_at=datetime.now(),
    )
    monkeypatch.setattr(ttyd_manager, "get_tab", lambda tid: tab if tid == tab.id else None)
    transports: list[InMemoryTransport] = []

    def make_transport(*args: Any, **kwargs: Any) -> InMemoryTransport:
        transport = InMemoryTransport(*args, **kwargs)
        transports.append(transport)
        return transport

    monkeypatch.setattr(tailer_module, "create_native_session", make_transport)
    return SimpleNamespace(
        tab=tab,
        transports=transports,
        session=stream_api._terminal_tab_session_or_404(tab.id),
        manager=stream_api._get_tab_tailer_manager(),
    )


async def test_chat_gate_queues_behind_user_turns_but_not_background_wakes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a turn this Bot must not cancel makes a Feishu message queue.

    A Sub-agent result handoff carries the main Agent's result: cancelling it
    would lose that result, so the Feishu message waits for the turn guard. A
    background wake or scheduled turn already yields to the user inside the send
    path, so the gate must report free instead of re-introducing the delay.
    """

    env = _native_chat_env(tmp_path, monkeypatch)
    session, manager, tab = env.session, env.manager, env.tab
    monkeypatch.setattr(chat_gate, "CHAT_QUEUE_POLL_SECONDS", 0.02)
    notices: list[str] = []

    async def on_wait() -> None:
        notices.append("queued")

    try:
        # A Sub-agent result handoff owns the Chat: the Feishu message queues.
        await manager.send_message(
            session,
            "[Sub-agent result] reviewer finished",
            [],
            "hub-message-sub-1",
            turn_metadata={
                "origin": "hub_message",
                "hub_message": {"message_id": "sub-1", "actor": "Sub-agent: reviewer"},
            },
        )
        assert await manager.active_turn_id(session) == "hub-message-sub-1"
        gate = asyncio.create_task(chat_gate.wait_tab_dispatch_ready(tab.id, 10.0, on_wait=on_wait))
        await asyncio.sleep(0.1)
        assert not gate.done(), "a result turn must not be reported as free"
        assert notices == ["queued"], "the user is told the message is queued"
        env.transports[0]._end_turn()
        assert await asyncio.wait_for(gate, 2) is chat_gate.TabDispatchReadiness.IDLE

        # A background wake is the send path's business: free, and no notice.
        await manager.send_message(
            session,
            "[Dot wake] patrol",
            [],
            "scheduled-wake-1",
            turn_metadata={"origin": "scheduled_task", "yields_to_user": True},
        )
        assert await manager.active_turn_id(session) == "scheduled-wake-1"
        assert (
            await chat_gate.wait_tab_dispatch_ready(tab.id, 10.0, on_wait=on_wait)
            is chat_gate.TabDispatchReadiness.IDLE
        )
        assert notices == ["queued"]
    finally:
        await manager.stop_all()
        stream_api._tab_tailer_manager = None


async def test_real_feishu_turn_parks_and_delivers_the_real_subagent_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both directions on the real path, not on a boolean stand-in.

    A real Feishu turn owns the Chat while a finished child result arrives. The
    result goes through the real submission contract (a ``delivery="inject"``
    send that the live user turn cannot accept), parks as ``waiting`` instead of
    being dropped, and is delivered to the transport exactly once after the
    Feishu turn ends. The Feishu side is queued by the same gate.
    """

    from claude_hub.services.chat_message_inbox import (
        ChatMessageInbox,
        InboxError,
        InboxEvidence,
        InboxTarget,
    )

    env = _native_chat_env(tmp_path, monkeypatch)
    session, manager, tab = env.session, env.manager, env.tab
    monkeypatch.setattr(chat_gate, "CHAT_QUEUE_POLL_SECONDS", 0.02)
    delivered: list[str] = []

    async def submit(item, before_delivery) -> None:
        # The same contract ``api/routes/agent_stream/messages._submit`` uses for
        # a background result: join the live turn in place or park, never cancel.
        try:
            await manager.send_message(
                session,
                item.message,
                [],
                item.turn_id,
                turn_metadata={
                    "origin": "hub_message",
                    "hub_message": {"message_id": item.message_id, "actor": item.actor},
                },
                before_delivery=before_delivery,
                allow_question_answer=False,
                delivery="inject",
            )
        except NativeSteerUnavailable as exc:
            raise InboxError(
                409, "Waiting for the current Chat turn", unaccepted=exc.authoritative_unaccepted
            ) from exc
        except RuntimeError as exc:
            if "turn is already in flight" in str(exc):
                raise InboxError(409, "Waiting for the current Chat turn") from exc
            raise
        delivered.append(item.message)

    async def evidence(_item) -> InboxEvidence:
        return InboxEvidence("absent")

    inbox = ChatMessageInbox(
        tmp_path / "inbox.json", lambda _tab: InboxTarget("inc-1"), submit, evidence
    )
    try:
        # The Feishu message is executing: a real user-owned turn holds the guard.
        await manager.send_message(
            session,
            "飞书消息：请总结",
            [],
            "feishu-turn-1",
            turn_metadata={"origin": "feishu"},
        )
        transport = env.transports[0]
        assert await manager.active_turn_id(session) == "feishu-turn-1"

        # The Feishu ingress queues behind it instead of being refused.
        gate = asyncio.create_task(chat_gate.wait_tab_dispatch_ready(tab.id, 10.0))
        await asyncio.sleep(0.1)
        assert not gate.done()

        # A finished child result arrives mid-turn and must not be lost.
        receipt = await inbox.enqueue_subagent_result(
            tab.id,
            subagent_id="sub-real-1",
            subagent_name="reviewer",
            turn_id="sub-turn-real-1",
            source_tab_id="child-tab",
            call_id="subagent-result:sub-real-1:sub-turn-real-1",
            message="[Sub-agent result] reviewer finished",
            label="Sub-agent result: reviewer",
        )
        await inbox.pump(tab.id)
        assert inbox.messages[receipt.message_id].state == "waiting"
        assert delivered == [], "a live user turn must not be interrupted"

        # The Feishu turn ends: the child result is delivered once, and the
        # queued Feishu message becomes eligible again.
        transport._end_turn()
        assert await asyncio.wait_for(gate, 2) is chat_gate.TabDispatchReadiness.IDLE
        inbox.note_runtime_ready(tab.id)
        await inbox.pump(tab.id)
        assert delivered == ["[Sub-agent result] reviewer finished"]
        assert inbox.messages[receipt.message_id].state == "accepted"
        assert "[Sub-agent result] reviewer finished" in transport.sent

        await inbox.pump(tab.id)
        assert len(delivered) == 1, "never delivered twice: no duplicate turn"
    finally:
        await inbox.stop()
        await manager.stop_all()
        stream_api._tab_tailer_manager = None
