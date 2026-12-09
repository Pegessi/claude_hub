"""Unit tests for real-time Feishu WebSocket event routing, courtesy/self-reply suppression, and /ai isolation."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from claude_hub.api import feishu_bot as bot_api
from claude_hub.services.dot import DotService, DotStore
from claude_hub.services.dot.events_gateway import ExternalEvent
from claude_hub.services.feishu_ai_command import (
    FeishuAiCommandService,
    FeishuMessageDedupStore,
)
from claude_hub.services.feishu_ai_poller import FeishuAiPoller
from claude_hub.services.feishu_realtime_events import (
    FeishuRealtimeEventConfig,
    FeishuRealtimeEventRouter,
    extract_mentioned_user_ids,
    extract_message_urls,
    is_courtesy_or_ack_only,
)
from claude_hub.services.feishu_user_client import (
    FeishuMessagePage,
    FeishuUserClient,
    FeishuUserMessage,
)
from claude_hub.services.feishu_user_token_store import FeishuUserTokenStore
from claude_hub.services.feishu_web_session.client import (
    CMD_PUSH_MESSAGES,
    PushedMessage,
    build_frontier_frame,
    parse_frontier_frame,
)
from claude_hub.services.feishu_web_session.codec import decode, encode
from claude_hub.services.feishu_web_session.rich import (
    CHAT_GROUP,
    CHAT_P2P,
    TYPE_POST,
    TYPE_TEXT,
    L,
    Node,
    T,
    WebChat,
    WebChatter,
    WebMessage,
    rich_text,
)
from claude_hub.services.feishu_web_session.store import (
    FeishuWebSession,
    FeishuWebSessionStore,
)

OWNER_WEB_UID = "7100000000000000001"
OWNER_OPEN_ID = "ou_owner_synthetic_1"
COLLEAGUE_WEB_UID = "7100000000000000002"
COLLEAGUE_OPEN_ID = "ou_colleague_synthetic_2"
ORDINARY_CHAT_WEB_ID = "7300000000000000010"
PRIORITY_CHAT_WEB_ID = "7300000000000000020"
PRIORITY_CHAT_OPEN_ID = "oc_priority_watch_group"
P2P_CHAT_WEB_ID = "7300000000000000030"


from tests.feishu_realtime_support import (
    _build_pushed_via_wire,
    _encode_rich_message,
    _setup_poller,
)


@pytest.fixture(autouse=True)
def immediate_debounce(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HUB_FEISHU_REALTIME_P2P_DEBOUNCE_SECONDS", "0")


@pytest.mark.parametrize(
    "text,expected",
    [
        ("收到", True),
        ("@Owner 收到，谢谢！", True),
        ("@Owner 好的，辛苦了 🙏", True),
        ('<p><at user_id="ou_1">@Owner</at> 好的谢谢 [抱拳]</p>', True),
        ("已经恢复了，不用看了，多谢！", True),
        ("ok, thanks!", True),
        ("+1", True),
        ("👍", True),
        ("[赞]", True),
        ("那路或多", True),
        ("@Colleague cc~", True),
        ("我先试试", True),
        ("我先看看", True),
        ("稍等", True),
        ("太牛逼了", True),
        ("两个agent互改mr？", False),
        ("@Owner 服务还是 OOM 报错，帮忙看下", False),
        ("收到，但这个链接还是挂了 https://compute.example.com/job/42", False),
        ("好的 https://compute.example.com/job/42", False),
        ("@Owner 为什么会出现超时？", False),
        ("@Owner 可以帮我检查下吗", False),
    ],
)
def test_is_courtesy_or_ack_only_classification(text: str, expected: bool) -> None:
    assert is_courtesy_or_ack_only(text) is expected


def test_extract_mentions_and_urls_from_richtext() -> None:
    nodes = [
        Node(text="@Owner", at=OWNER_WEB_UID),
        T(" 请看故障面板 "),
        L("任务详情", "https://compute.example.com/job/1001"),
        T(" 以及 https://monitor.example.com/alert/2002。"),
    ]
    typ, content = _encode_rich_message(nodes, is_post=True, title="线上告警")
    assert extract_mentioned_user_ids(typ, content) == (OWNER_WEB_UID,)
    urls = extract_message_urls(typ, content)
    assert urls == (
        "https://compute.example.com/job/1001",
        "https://monitor.example.com/alert/2002",
    )


@pytest.mark.asyncio
async def test_realtime_at_me_triggers_immediately_and_deduplicates(
    tmp_path: Path,
) -> None:
    emitted: list[ExternalEvent] = []

    async def sink(event: ExternalEvent) -> bool:
        emitted.append(event)
        return True

    poller, _svc, _uc = _setup_poller(
        tmp_path,
        realtime_config=FeishuRealtimeEventConfig(enabled=True),
        event_sink=sink,
    )

    # 1. Non-owner @current_user via richText TAG_AT in an ordinary group chat triggers immediately
    pushed_at_me = _build_pushed_via_wire(
        msg_id="7400000000000000101",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[
            Node(text="@Owner", at=OWNER_WEB_UID),
            T(" 推理服务启动报错 OOM，麻烦看下 https://compute.example.com/job/101"),
        ],
        at_me=False,
    )
    triggered = await poller.handle_pushed_web_message(pushed_at_me)
    assert triggered is True
    assert len(emitted) == 1
    assert emitted[0].source == "feishu"
    assert emitted[0].event_type == "im.mention"
    assert emitted[0].severity == "normal"
    assert emitted[0].dedupe_key == "7400000000000000101"
    assert str(emitted[0].url) == "https://compute.example.com/job/101"
    assert emitted[0].payload["trigger_reason"] == "mention"

    # Duplicate push of the same message is suppressed
    dup = await poller.handle_pushed_web_message(pushed_at_me)
    assert dup is False
    assert len(emitted) == 1

    # 2. @all noise must NOT trigger @me
    pushed_at_all = _build_pushed_via_wire(
        msg_id="7400000000000000102",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[
            Node(text="@所有人", at="all"),
            T(" 今晚例行发布通知"),
        ],
        at_me=True,
    )
    assert await poller.handle_pushed_web_message(pushed_at_all) is False
    assert len(emitted) == 1

    # 3. Self-sent @me must NOT trigger an alert
    pushed_self = _build_pushed_via_wire(
        msg_id="7400000000000000103",
        from_id=OWNER_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[
            Node(text="@Owner", at=OWNER_WEB_UID),
            T(" 备忘录测试"),
        ],
        at_me=True,
    )
    assert await poller.handle_pushed_web_message(pushed_self) is False
    assert len(emitted) == 1


@pytest.mark.asyncio
async def test_watch_group_unmentioned_url_triggers_while_ordinary_group_has_zero_false_positives(
    tmp_path: Path,
) -> None:
    emitted: list[ExternalEvent] = []

    async def sink(event: ExternalEvent) -> bool:
        emitted.append(event)
        return True

    cfg = FeishuRealtimeEventConfig(
        enabled=True,
        watch_chat_ids=frozenset({PRIORITY_CHAT_OPEN_ID.casefold()}),
        url_patterns=(r"https?://(?:compute|eval)\.example\.com/(?:job|arena)/\w+",),
    )
    poller, _svc, uc = _setup_poller(tmp_path, realtime_config=cfg, event_sink=sink)
    wt = uc._get_web_transport()
    assert wt is not None
    # Seed chat mapping from numeric web chat ID to configured OpenAPI oc_ chat ID
    wt._remember_chat(
        WebChat(
            id=PRIORITY_CHAT_WEB_ID,
            type=CHAT_GROUP,
            name="Synthetic Priority Group",
            open_chat_id=PRIORITY_CHAT_OPEN_ID,
        )
    )

    # 1. Ordinary group chat with matching fault URL (no @me) -> ZERO false trigger
    ordinary_with_url = _build_pushed_via_wire(
        msg_id="7400000000000000201",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[
            T("分享一个任务链接 "),
            L("任务 9001", "https://compute.example.com/job/9001"),
        ],
        at_me=False,
    )
    assert await poller.handle_pushed_web_message(ordinary_with_url) is False
    assert len(emitted) == 0

    # 2. Priority watch group with non-matching URL (no @me) -> ZERO false trigger
    priority_unrelated_url = _build_pushed_via_wire(
        msg_id="7400000000000000202",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=PRIORITY_CHAT_WEB_ID,
        nodes=[
            T("普通文档参考 https://docs.example.org/guide/intro"),
        ],
        at_me=False,
    )
    assert await poller.handle_pushed_web_message(priority_unrelated_url) is False
    assert len(emitted) == 0

    # 3. Priority watch group with matching fault/task URL (even without @me) -> IMMEDIATE trigger
    priority_fault_url = _build_pushed_via_wire(
        msg_id="7400000000000000203",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=PRIORITY_CHAT_WEB_ID,
        nodes=[
            T("线上评测实例卡住了，链接："),
            L("Arena 7788", "https://eval.example.com/arena/7788"),
        ],
        at_me=False,
        is_post=True,
        title="重保问题上报",
    )
    assert await poller.handle_pushed_web_message(priority_fault_url) is True
    assert len(emitted) == 1
    assert emitted[0].event_type == "im.watch_chat_url"
    assert emitted[0].severity == "normal"
    assert str(emitted[0].url) == "https://eval.example.com/arena/7788"
    assert emitted[0].payload["chat_id"] == PRIORITY_CHAT_OPEN_ID
    assert emitted[0].payload["trigger_reason"] == "watch_chat_url"
    assert poller.status_dict()["realtime_events_emitted"] == 1


@pytest.mark.asyncio
async def test_self_reply_and_courtesy_closing_suppression(tmp_path: Path) -> None:
    emitted: list[ExternalEvent] = []

    async def sink(event: ExternalEvent) -> bool:
        emitted.append(event)
        return True

    cfg = FeishuRealtimeEventConfig(
        enabled=True,
        watch_chat_ids=frozenset({PRIORITY_CHAT_WEB_ID}),
        url_patterns=(r"https?://compute\.example\.com/job/\d+",),
    )
    poller, _svc, uc = _setup_poller(tmp_path, realtime_config=cfg, event_sink=sink)

    # 1. Courtesy closing with @me ("@Owner 收到，谢谢！") is silently suppressed
    courtesy_push = _build_pushed_via_wire(
        msg_id="7400000000000000301",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[Node(text="@Owner", at=OWNER_WEB_UID), T(" 收到，谢谢！")],
        create_time_s=1_760_000_300,
        at_me=True,
    )
    assert await poller.handle_pushed_web_message(courtesy_push) is False
    assert len(emitted) == 0
    assert poller.realtime_router.suppressed_courtesy_count == 1

    # 2. Owner already replied in the same topic/thread -> earlier/concurrent trigger is suppressed
    topic_id = "7500000000000000001"
    owner_reply_push = _build_pushed_via_wire(
        msg_id="7400000000000000303",
        from_id=OWNER_WEB_UID,
        chat_id=PRIORITY_CHAT_WEB_ID,
        nodes=[T("我已经在排查这个任务了，稍等")],
        create_time_s=1_760_000_320,
        position=0,
        root_id=topic_id,
        parent_id="7400000000000000302",
        thread_id=topic_id,
    )
    assert await poller.handle_pushed_web_message(owner_reply_push) is False

    question_already_answered = _build_pushed_via_wire(
        msg_id="7400000000000000302",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=PRIORITY_CHAT_WEB_ID,
        nodes=[
            Node(text="@Owner", at=OWNER_WEB_UID),
            T(" 帮忙看下这个任务失败 https://compute.example.com/job/302"),
        ],
        create_time_s=1_760_000_310,
        position=0,
        root_id=topic_id,
        thread_id=topic_id,
        at_me=True,
    )
    assert await poller.handle_pushed_web_message(question_already_answered) is False
    assert len(emitted) == 0
    assert poller.realtime_router.suppressed_replied_count == 1

    # 2b. A reply in the same topic that explicitly @-mentions ANOTHER colleague (not owner) is suppressed
    other_colleague_reply = _build_pushed_via_wire(
        msg_id="7400000000000000309",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=PRIORITY_CHAT_WEB_ID,
        nodes=[
            Node(text="@OtherPeer", at="7100000000000000099"),
            T(" 这个你能看吗？"),
        ],
        create_time_s=1_760_000_330,
        position=0,
        root_id=topic_id,
        thread_id=topic_id,
        at_me=False,
    )
    assert await poller.handle_pushed_web_message(other_colleague_reply) is False
    assert len(emitted) == 0
    assert poller.realtime_router.suppressed_courtesy_count == 2

    # 3. A NEW follow-up question in the same thread AFTER the owner's reply IS triggered
    later_followup = _build_pushed_via_wire(
        msg_id="7400000000000000304",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=PRIORITY_CHAT_WEB_ID,
        nodes=[
            Node(text="@Owner", at=OWNER_WEB_UID),
            T(" 重试后新日志还是报错 https://compute.example.com/job/304"),
        ],
        create_time_s=1_760_000_350,
        position=0,
        root_id=topic_id,
        thread_id=topic_id,
        at_me=True,
    )
    assert await poller.handle_pushed_web_message(later_followup) is True
    assert len(emitted) == 1
    assert emitted[0].dedupe_key == "7400000000000000304"

    # 4. Latest-messages check via user_client.list_messages_page suppresses when owner replied on another device
    uc.list_messages_page = AsyncMock(  # type: ignore[method-assign]
        return_value=FeishuMessagePage(
            items=(
                FeishuUserMessage(
                    message_id="7400000000000000306",
                    chat_id=P2P_CHAT_WEB_ID,
                    sender_open_id=OWNER_OPEN_ID,
                    sender_type="user",
                    msg_type="text",
                    text="刚刚在手机上回你了，已经修好",
                    create_time_ms=1_760_000_410_000,
                ),
            ),
            has_more=False,
            page_token="",
        )
    )
    dm_question = _build_pushed_via_wire(
        msg_id="7400000000000000305",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=P2P_CHAT_WEB_ID,
        chat_type=CHAT_P2P,
        nodes=[Node(text="@Owner", at=OWNER_WEB_UID), T(" 请问服务恢复了吗？")],
        create_time_s=1_760_000_400,
        at_me=True,
    )
    assert await poller.handle_pushed_web_message(dm_question) is False
    assert len(emitted) == 1
    assert poller.realtime_router.suppressed_replied_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("realtime_enabled", [True, False])
async def test_ai_command_unaffected_and_records_owner_activity(
    tmp_path: Path, realtime_enabled: bool
) -> None:
    emitted: list[ExternalEvent] = []
    dispatched_prompts: list[str] = []

    async def sink(event: ExternalEvent) -> bool:
        emitted.append(event)
        return True

    poller, service, _uc = _setup_poller(
        tmp_path,
        realtime_config=FeishuRealtimeEventConfig(
            enabled=realtime_enabled,
            watch_chat_ids=frozenset({ORDINARY_CHAT_WEB_ID}),
            url_patterns=(r"https?://compute\.example\.com/job/\d+",),
        ),
        event_sink=sink,
        dispatched_prompts=dispatched_prompts,
    )

    ai_cmd_push = _build_pushed_via_wire(
        msg_id="7400000000000000501",
        from_id=OWNER_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[T("/ai 总结当前话题 https://compute.example.com/job/501")],
        create_time_s=1_760_000_500,
        position=50,
    )
    accepted = await poller.handle_pushed_web_message(ai_cmd_push)
    assert accepted is True
    assert poller.status_dict()["commands_detected"] == 1
    assert len(emitted) == 0
    await poller.wait_for_inflight(timeout=3.0)
    assert len(dispatched_prompts) == 1
    assert "总结当前话题" in dispatched_prompts[0]
    assert poller.status_dict()["commands_succeeded"] == 1
    await poller.quiesce()


@pytest.mark.asyncio
async def test_r2_frontier_intake_never_blocks_subsequent_ai_command_when_sink_stalls(
    tmp_path: Path,
) -> None:
    """R2 regression: a stalled event sink in a multi-push frame must not delay /ai intake."""
    sink_entered = asyncio.Event()
    release_sink = asyncio.Event()
    emitted: list[ExternalEvent] = []
    dispatched_prompts: list[str] = []

    async def slow_sink(event: ExternalEvent) -> bool:
        sink_entered.set()
        await release_sink.wait()
        emitted.append(event)
        return True

    poller, _service, uc = _setup_poller(
        tmp_path,
        realtime_config=FeishuRealtimeEventConfig(enabled=True),
        event_sink=slow_sink,
        dispatched_prompts=dispatched_prompts,
    )
    wt = uc._get_web_transport()
    assert wt is not None
    poller._active_web_transport = wt
    listener = wt.create_frontier_listener(
        poller._handle_frontier_pushed_web_message,
        on_state=poller._on_frontier_state,
    )

    p1 = _build_pushed_via_wire(
        msg_id="7400000000000000701",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[Node(text="@Owner", at=OWNER_WEB_UID), T(" 帮忙排查超时问题")],
        create_time_s=1_760_000_701,
        position=1,
        at_me=True,
    )
    p2 = _build_pushed_via_wire(
        msg_id="7400000000000000702",
        from_id=OWNER_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[T("/ai 立即执行命令")],
        create_time_s=1_760_000_702,
        position=2,
    )

    # Deliver a single frame with two pushes ([mention, /ai]) or two consecutive frames while slow_sink is blocked
    _, m1_bytes = _encode_rich_message(
        [Node(text="@Owner", at=OWNER_WEB_UID), T(" 帮忙排查超时问题")]
    )
    _, m2_bytes = _encode_rich_message([T("/ai 立即执行命令")])
    push_payload = {
        "messages": {
            p1.message.id: {
                "id": p1.message.id,
                "type": TYPE_TEXT,
                "fromId": COLLEAGUE_WEB_UID,
                "createTime": 1_760_000_701,
                "content": base64.b64encode(m1_bytes).decode("ascii"),
                "chatId": ORDINARY_CHAT_WEB_ID,
                "position": 1,
                "chatType": CHAT_GROUP,
            },
            p2.message.id: {
                "id": p2.message.id,
                "type": TYPE_TEXT,
                "fromId": OWNER_WEB_UID,
                "createTime": 1_760_000_702,
                "content": base64.b64encode(m2_bytes).decode("ascii"),
                "chatId": ORDINARY_CHAT_WEB_ID,
                "position": 2,
                "chatType": CHAT_GROUP,
            },
        },
        "messagesAtMe": {p1.message.id: True},
    }
    raw_frame = build_frontier_frame(
        {
            "payloadType": 1,
            "cmd": CMD_PUSH_MESSAGES,
            "sid": "sid-multi",
            "payload": base64.b64encode(encode("PushMessagesRequest", push_payload)).decode(
                "ascii"
            ),
        },
        now_ms=1_760_000_702_000,
    )

    await listener.handle_raw_frame(raw_frame, AsyncMock())
    # Even while slow_sink is still blocked, the second message (/ai command) is already detected!
    assert poller.status_dict()["commands_detected"] == 1
    await asyncio.wait_for(sink_entered.wait(), timeout=2.0)
    assert len(emitted) == 0
    release_sink.set()
    await poller.wait_for_inflight(timeout=3.0)
    assert len(emitted) == 1
    assert len(dispatched_prompts) == 1
    await poller.quiesce()


@pytest.mark.asyncio
async def test_r3_distinct_message_ids_with_identical_text_both_trigger(
    tmp_path: Path,
) -> None:
    """R3 regression: two distinct wire message IDs with identical text (24h apart or another topic) both trigger."""
    emitted: list[ExternalEvent] = []

    async def sink(event: ExternalEvent) -> bool:
        emitted.append(event)
        return True

    poller, _svc, _uc = _setup_poller(
        tmp_path,
        realtime_config=FeishuRealtimeEventConfig(enabled=True),
        event_sink=sink,
    )
    first = _build_pushed_via_wire(
        msg_id="7400000000000000801",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[
            Node(text="@Owner", at=OWNER_WEB_UID),
            T(" 线上推理服务报错 OOM，麻烦看下"),
        ],
        create_time_s=1_760_000_000,
        position=10,
        at_me=True,
    )
    second_24h_later = _build_pushed_via_wire(
        msg_id="7400000000000000802",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[
            Node(text="@Owner", at=OWNER_WEB_UID),
            T(" 线上推理服务报错 OOM，麻烦看下"),
        ],
        create_time_s=1_760_086_400,
        position=25,
        at_me=True,
    )
    third_other_topic = _build_pushed_via_wire(
        msg_id="7400000000000000803",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[
            Node(text="@Owner", at=OWNER_WEB_UID),
            T(" 线上推理服务报错 OOM，麻烦看下"),
        ],
        create_time_s=1_760_000_005,
        position=11,
        root_id="7500000000000000800",
        thread_id="7500000000000000800",
        at_me=True,
    )
    assert await poller.handle_pushed_web_message(first) is True
    assert await poller.handle_pushed_web_message(second_24h_later) is True
    assert await poller.handle_pushed_web_message(third_other_topic) is True
    assert [e.dedupe_key for e in emitted] == [
        "7400000000000000801",
        "7400000000000000802",
        "7400000000000000803",
    ]


@pytest.mark.asyncio
async def test_r4_same_second_owner_message_preceding_question_does_not_suppress(
    tmp_path: Path,
) -> None:
    """R4 regression: owner message at position 10 followed by a new question at position 11 in the same second must trigger."""
    emitted: list[ExternalEvent] = []

    async def sink(event: ExternalEvent) -> bool:
        emitted.append(event)
        return True

    poller, _svc, _uc = _setup_poller(
        tmp_path,
        realtime_config=FeishuRealtimeEventConfig(enabled=True),
        event_sink=sink,
    )
    owner_msg = _build_pushed_via_wire(
        msg_id="7400000000000000901",
        from_id=OWNER_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[T("我先把上个问题关了")],
        create_time_s=1_760_000_900,
        position=10,
    )
    colleague_q_same_second = _build_pushed_via_wire(
        msg_id="7400000000000000902",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[Node(text="@Owner", at=OWNER_WEB_UID), T(" 新集群节点报错，帮忙看下")],
        create_time_s=1_760_000_900,
        position=11,
        at_me=True,
    )
    assert await poller.handle_pushed_web_message(owner_msg) is False
    assert await poller.handle_pushed_web_message(colleague_q_same_second) is True
    assert len(emitted) == 1
    assert poller.realtime_router.suppressed_replied_count == 0


def test_r5_regex_with_comma_quantifiers_parsed_intact_from_env_and_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 regression: regex quantifiers like {2,4} must not be split on commas in ENV or JSON config."""
    from claude_hub.services.feishu_realtime_events import matches_fault_or_task_url

    monkeypatch.setenv("CLAUDE_HUB_HOME", str(tmp_path / "hub"))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(tmp_path / "hub" / "workspaces"))
    (tmp_path / "hub").mkdir(parents=True, exist_ok=True)
    pattern = r"https://compute\.example\.com/job/\d{2,4}$"

    # 1. ENV form
    monkeypatch.setenv("CLAUDE_HUB_FEISHU_WATCH_URL_REGEX", pattern)
    cfg_env = FeishuRealtimeEventConfig.from_runtime()
    assert cfg_env.url_patterns == (pattern,)
    assert matches_fault_or_task_url("https://compute.example.com/job/123", cfg_env) is True
    assert matches_fault_or_task_url("https://compute.example.com/job/1", cfg_env) is False

    # 2. JSON-list form
    monkeypatch.delenv("CLAUDE_HUB_FEISHU_WATCH_URL_REGEX", raising=False)
    (tmp_path / "hub" / "local_runtime_settings.json").write_text(
        json.dumps({"url_patterns": [pattern]}),
        encoding="utf-8",
    )
    cfg_json = FeishuRealtimeEventConfig.from_runtime()
    assert cfg_json.url_patterns == (pattern,)
    assert matches_fault_or_task_url("https://compute.example.com/job/123", cfg_json) is True

    # 3. Literal top-level comma in ENV regex string is also preserved intact
    (tmp_path / "hub" / "local_runtime_settings.json").unlink()
    literal_comma_pattern = r"https://compute\.example\.com/task/foo,bar$"
    monkeypatch.setenv("CLAUDE_HUB_FEISHU_WATCH_URL_REGEX", literal_comma_pattern)
    cfg_comma = FeishuRealtimeEventConfig.from_runtime()
    assert cfg_comma.url_patterns == (literal_comma_pattern,)
    assert matches_fault_or_task_url("https://compute.example.com/task/foo,bar", cfg_comma) is True
    assert matches_fault_or_task_url("https://compute.example.com/task/foo", cfg_comma) is False


@pytest.mark.asyncio
async def test_r1_uncovered_p2p_and_delivery_failure_preserve_patrol_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 regression: unmentioned P2P questions and delivery failures keep feishu_due=True for fallback patrol."""
    import claude_hub.services.feishu_ai_poller as poller_mod
    from claude_hub.services.feishu_realtime_events import (
        is_feishu_realtime_stream_healthy,
    )

    should_fail = False

    async def flaky_sink(_event: ExternalEvent) -> bool:
        if should_fail:
            raise httpx.ConnectError("dot gateway temporarily unreachable")
        return True

    poller, _svc, _uc = _setup_poller(
        tmp_path,
        realtime_config=FeishuRealtimeEventConfig(
            enabled=True,
            suppress_patrol_when_healthy=True,
        ),
        event_sink=flaky_sink,
    )
    monkeypatch.setattr(poller_mod, "_DEFAULT_AI_POLLER", poller)
    from claude_hub.services.feishu_web_session.rich import FeedPage

    wt = _uc._get_web_transport()
    assert wt is not None
    wt._web.feed_cards = AsyncMock(return_value=FeedPage())
    wt._web.chats = AsyncMock(return_value={PRIORITY_CHAT_WEB_ID: WebChat(id=PRIORITY_CHAT_WEB_ID)})
    poller._active_web_transport = wt
    poller._frontier_task = type("FakeTask", (), {"done": lambda self: False})()  # type: ignore[assignment]
    poller._on_frontier_state(None)
    assert poller._replay_task is not None
    await poller._replay_task

    now = datetime(2026, 11, 14, 3, 0, tzinfo=timezone.utc)
    assert is_feishu_realtime_stream_healthy() is True

    # Non-owner direct messages use the realtime route without a fallback.
    plain_dm = _build_pushed_via_wire(
        msg_id="7400000000000001001",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=P2P_CHAT_WEB_ID,
        chat_type=CHAT_P2P,
        nodes=[T("服务启动报错 OOM 了，能帮忙看看吗？")],
        create_time_s=1_760_001_001,
    )
    assert await poller.handle_pushed_web_message(plain_dm) is True
    assert poller.realtime_router.needs_patrol_fallback is False

    should_fail = True
    # 2. Delivery failure on @me event also marks fallback needed so patrol can catch it
    mention_msg = _build_pushed_via_wire(
        msg_id="7400000000000001002",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[Node(text="@Owner", at=OWNER_WEB_UID), T(" 任务卡住了，麻烦看下")],
        create_time_s=1_760_001_002,
        at_me=True,
    )
    assert await poller.handle_pushed_web_message(mention_msg) is False
    assert poller.realtime_router.delivery_failed_count == 1
    assert poller.realtime_router.needs_patrol_fallback is True
    poller._frontier_task = None


@pytest.mark.asyncio
async def test_c2_r1_receipt_backed_patrol_suppression_retains_unhandled_backlog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C2-R1 regression: filter_unanswered must retain unhandled @me/watch-URL messages even when realtime_healthy=True."""
    from claude_hub.services.demand_patrol import feishu_triage as triage_mod
    from claude_hub.services.demand_patrol.feishu_triage import (
        _candidate,
        filter_unanswered,
    )
    from claude_hub.services.feishu_realtime_events import FeishuRealtimeEventRouter

    assert FeishuRealtimeEventConfig(p2p_debounce_seconds=0).suppress_patrol_when_healthy is True

    router = FeishuRealtimeEventRouter(
        config=FeishuRealtimeEventConfig(
            enabled=True,
            watch_chat_ids=frozenset({"oc_priority_group"}),
            url_patterns=(r"https?://compute\.example\.com/job/\d+",),
        )
    )
    monkeypatch.setattr(triage_mod, "get_feishu_realtime_event_router", lambda: router)

    unhandled_mention = _candidate(
        {
            "message_id": "om_unhandled_mention",
            "chat_id": "oc_group_1",
            "chat_name": "普通研发群",
            "chat_type": "group",
            "create_time": "1760002000000",
            "sender": {"id": "ou_colleague", "name": "Alice"},
            "content": "@Owner 启动报错 OOM，麻烦看下？",
            "mentions": [{"id": OWNER_OPEN_ID}],
        }
    )
    # Without a handled receipt, filter_unanswered retains the candidate even when realtime_healthy=True
    cands_unhealthy, ans_unhealthy = filter_unanswered(
        [unhandled_mention], OWNER_OPEN_ID, [], realtime_healthy=False
    )
    cands_healthy, ans_healthy = filter_unanswered(
        [unhandled_mention], OWNER_OPEN_ID, [], realtime_healthy=True
    )
    assert [c.message_id for c in cands_unhealthy] == ["om_unhandled_mention"]
    assert ans_unhealthy == []
    assert [c.message_id for c in cands_healthy] == ["om_unhandled_mention"]
    assert ans_healthy == []

    # Once a real receipt is recorded, filter_unanswered suppresses the duplicate
    router._record_handled(
        "7400000000000002000",
        alias_id="om_unhandled_mention",
        chat_keys={"oc_group_1"},
        sender_ids={"ou_colleague"},
        text="@Owner 启动报错 OOM，麻烦看下？",
        created_at_ms=1_760_002_000_000,
    )
    cands_after, ans_after = filter_unanswered(
        [unhandled_mention], OWNER_OPEN_ID, [], realtime_healthy=True
    )
    assert cands_after == []
    assert ans_after == ["om_unhandled_mention"]


def test_c2_r3_cross_namespace_dedupe_rejects_conflicting_alias_different_topic_and_missing_chat() -> (
    None
):
    """C2-R3 regression: cross-namespace matching must reject conflicting aliases, different topics/times, and missing chat."""
    from claude_hub.services.feishu_realtime_events import FeishuRealtimeEventRouter

    router = FeishuRealtimeEventRouter()
    text = "@Owner 线上推理服务报错 OOM，麻烦看下"
    ts_ms = 1_760_003_000_000

    # 1. Record with a known verified OpenAPI alias om_known_A
    router._record_handled(
        "7400000000000003001",
        alias_id="om_known_A",
        chat_keys={"oc_chat_1"},
        thread_id="omt_topic_1",
        sender_ids={"ou_alice"},
        text=text,
        created_at_ms=ts_ms,
    )
    assert router.is_message_handled("om_known_A") is True
    # A different OpenAPI ID om_new_B must NEVER match a record already bound to om_known_A
    assert (
        router.is_message_handled(
            "om_new_B",
            chat_id="oc_chat_1",
            thread_id="omt_topic_1",
            sender_id="ou_alice",
            text=text,
            created_at_ms=ts_ms,
        )
        is False
    )

    # 2. Record an unaliased web message ID
    router._record_handled(
        "7400000000000003002",
        chat_keys={"oc_chat_1"},
        thread_id="omt_topic_1",
        sender_ids={"ou_alice"},
        text=text,
        created_at_ms=ts_ms,
    )
    # Different thread -> False
    assert (
        router.is_message_handled(
            "om_other_thread",
            chat_id="oc_chat_1",
            thread_id="omt_topic_2",
            sender_id="ou_alice",
            text=text,
            created_at_ms=ts_ms,
        )
        is False
    )
    # Timestamp +1s -> False
    assert (
        router.is_message_handled(
            "om_plus_1s",
            chat_id="oc_chat_1",
            thread_id="omt_topic_1",
            sender_id="ou_alice",
            text=text,
            created_at_ms=ts_ms + 1000,
        )
        is False
    )
    # Missing chat_id -> False
    assert (
        router.is_message_handled(
            "om_missing_chat",
            chat_id="",
            thread_id="omt_topic_1",
            sender_id="ou_alice",
            text=text,
            created_at_ms=ts_ms,
        )
        is False
    )
    # Different sender -> False
    assert (
        router.is_message_handled(
            "om_other_sender",
            chat_id="oc_chat_1",
            thread_id="omt_topic_1",
            sender_id="ou_bob",
            text=text,
            created_at_ms=ts_ms,
        )
        is False
    )
    # No cross-namespace content guess is accepted.
    assert (
        router.is_message_handled(
            "om_exact_1",
            chat_id="oc_chat_1",
            thread_id="omt_topic_1",
            sender_id="ou_alice",
            text=text,
            created_at_ms=ts_ms,
        )
        is False
    )
    assert (
        router.is_message_handled(
            "om_exact_2",
            chat_id="oc_chat_1",
            thread_id="omt_topic_1",
            sender_id="ou_alice",
            text=text,
            created_at_ms=ts_ms,
        )
        is False
    )


@pytest.mark.asyncio
async def test_c2_r4_equal_second_history_page_and_slow_triage_thread_quote_do_not_suppress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C2-R4 regression: list_messages_page with ascending-position messages_at and _is_answered_by on equal-time unrelated thread quotes must not suppress."""
    from claude_hub.services.demand_patrol.feishu_triage import (
        _candidate,
        _is_answered_by,
    )
    from claude_hub.services.feishu_web_session.rich import WebChat

    emitted: list[ExternalEvent] = []

    async def sink(event: ExternalEvent) -> bool:
        emitted.append(event)
        return True

    poller, _svc, uc = _setup_poller(
        tmp_path,
        realtime_config=FeishuRealtimeEventConfig(enabled=True),
        event_sink=sink,
    )
    wt = uc._get_web_transport()
    assert wt is not None

    # Mock web_client.chats and web_client.messages_at returning ascending positions [pos 10 (owner), pos 11 (question)] at the same second
    owner_pushed = _build_pushed_via_wire(
        msg_id="7400000000000004010",
        from_id=OWNER_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[T("我先看下上一个问题")],
        create_time_s=1_760_004_000,
        position=10,
    )
    question_pushed = _build_pushed_via_wire(
        msg_id="7400000000000004011",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[Node(text="@Owner", at=OWNER_WEB_UID), T(" 这个新报错帮忙看下？")],
        create_time_s=1_760_004_000,
        position=11,
        at_me=True,
    )

    async def fake_chats(_chat_ids: list[str]) -> dict[str, WebChat]:
        return {
            ORDINARY_CHAT_WEB_ID: WebChat(
                id=ORDINARY_CHAT_WEB_ID,
                name="普通研发讨论群",
                last_position=11,
            )
        }

    async def fake_messages_at(_chat_id: str, _positions: list[int]) -> list[Any]:
        # Real messages_at sorts ascending by position: pos 10 before pos 11
        return [owner_pushed.message, question_pushed.message]

    monkeypatch.setattr(wt.web_client, "chats", fake_chats)
    monkeypatch.setattr(wt.web_client, "messages_at", fake_messages_at)

    # Deliver question_pushed directly (so only _verify_unanswered_via_client -> list_messages_page sees owner_pushed)
    assert await poller.handle_pushed_web_message(question_pushed) is True
    assert len(emitted) == 1
    assert poller.realtime_router.suppressed_replied_count == 0

    # Also verify slow-patrol _is_answered_by does not treat an equal-timestamp quote of an earlier message in the same thread as answering the new question
    q_cand = _candidate(
        {
            "message_id": "om_q_new",
            "chat_id": "oc_chat",
            "chat_type": "group",
            "thread_id": "omt_thread_1",
            "reply_to": "om_root",
            "create_time": "1760004000000",
            "sender": {"id": "ou_colleague", "name": "Alice"},
            "content": "@Owner 新问题报错了",
            "mentions": [{"id": OWNER_OPEN_ID}],
        }
    )
    own_unrelated_quote_same_sec = _candidate(
        {
            "message_id": "om_own_quote_earlier",
            "chat_id": "oc_chat",
            "chat_type": "group",
            "thread_id": "omt_thread_1",
            "reply_to": "om_unrelated_old_msg",
            "create_time": "1760004000000",
            "sender": {"id": OWNER_OPEN_ID, "name": "Owner"},
            "content": "顺便回复一下上面那条旧消息",
            "mentions": [],
        }
    )
    assert _is_answered_by(q_cand, own_unrelated_quote_same_sec) is False


@pytest.mark.asyncio
async def test_sibling_29c6249b_gateway_coexistence_suppresses_courtesy_and_suppressed_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Coexistence with 29c6249b: courtesy mentions or messages suppressed by realtime are rejected at submit_external_event."""
    from claude_hub.services.dot.events_gateway import submit_external_event

    dot = DotService(DotStore(tmp_path / "dot"))
    monkeypatch.setattr(dot, "is_set_up", lambda: True)
    dot.wake_for_external_event = AsyncMock()  # type: ignore[method-assign]
    monkeypatch.setattr("claude_hub.services.dot.get_dot_service", lambda: dot)

    # 1. Legacy 90s bridge submits a courtesy @me mention ("@Owner 收到，谢谢！") -> suppressed at gateway
    courtesy_bridge_event = ExternalEvent(
        source="feishu",
        event_type="im.mention",
        dedupe_key="om_bridge_courtesy_1",
        severity="urgent",
        title="Feishu mention",
        summary=" Group · Alice · @Owner 收到，谢谢！",
        payload={
            "chat_id": "oc_group_1",
            "message_id": "om_bridge_courtesy_1",
            "text": "@Owner 收到，谢谢！",
        },
    )
    assert await submit_external_event(courtesy_bridge_event, dot) is False
    assert dot.store.list_inbox() == []
    dot.wake_for_external_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_default_background_triage_passive_dot_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(tmp_path / "hub"))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(tmp_path / "hub" / "workspaces"))
    (tmp_path / "hub").mkdir(parents=True, exist_ok=True)
    (tmp_path / "hub" / "local_runtime_settings.json").write_text(
        json.dumps(
            {
                "CLAUDE_HUB_FEISHU_WATCH_CHAT_IDS": [PRIORITY_CHAT_WEB_ID],
                "CLAUDE_HUB_FEISHU_WATCH_URL_REGEX": r"https?://compute\.example\.com/job/\d+",
                "CLAUDE_HUB_FEISHU_SUPPRESS_PATROL_WHEN_HEALTHY": True,
            }
        ),
        encoding="utf-8",
    )

    dot = DotService(DotStore(tmp_path / "dot"))
    monkeypatch.setattr(dot, "is_set_up", lambda: True)
    dot.wake_for_external_event = AsyncMock()  # type: ignore[method-assign]
    monkeypatch.setattr("claude_hub.services.dot.get_dot_service", lambda: dot)

    from claude_hub.services.feishu_realtime_agent import RealtimeDecision

    notify = AsyncMock(return_value=(True, "om_notice", "app"))
    monkeypatch.setattr(bot_api, "push_shared_card_to_tab", notify)
    monkeypatch.setattr(dot, "tab_id", lambda: "dot-tab")
    monkeypatch.setattr(
        "claude_hub.services.feishu_realtime_delivery.diagnose_realtime_event",
        AsyncMock(
            return_value=RealtimeDecision(
                decision="notify",
                summary="A worker disconnected.",
                reply_draft="Please check the worker logs.",
            )
        ),
    )
    poller, _svc, _uc = _setup_poller(tmp_path)
    pushed = _build_pushed_via_wire(
        msg_id="7400000000000000601",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=PRIORITY_CHAT_WEB_ID,
        nodes=[T("节点掉线告警 https://compute.example.com/job/601")],
        create_time_s=1_760_000_600,
    )
    assert await poller.handle_pushed_web_message(pushed) is True
    dot.wake_for_external_event.assert_not_awaited()
    inbox = dot.store.list_inbox()
    assert len(inbox) == 1
    assert inbox[0]["event_type"] == "triage.im.watch_chat_url"
    assert inbox[0]["severity"] == "normal"
    assert inbox[0]["payload"]["reply_draft"] == "Please check the worker logs."
    notify.assert_awaited_once()

    # Verify 20m slow patrol is suppressed when the WebSocket realtime stream is healthy and opt-in enabled
    now = datetime(2026, 11, 14, 3, 0, tzinfo=timezone.utc)

    # Also verify automatic health tracking on the singleton poller
    import claude_hub.services.feishu_ai_poller as poller_mod
    from claude_hub.services.feishu_realtime_events import (
        is_feishu_realtime_stream_healthy,
    )

    monkeypatch.setattr(poller_mod, "_DEFAULT_AI_POLLER", poller)
    from claude_hub.services.feishu_web_session.rich import FeedPage

    wt = _uc._get_web_transport()
    assert wt is not None
    wt._web.feed_cards = AsyncMock(return_value=FeedPage())
    wt._web.chats = AsyncMock(return_value={PRIORITY_CHAT_WEB_ID: WebChat(id=PRIORITY_CHAT_WEB_ID)})
    poller._active_web_transport = wt
    poller._frontier_task = type("FakeTask", (), {"done": lambda self: False})()  # type: ignore[assignment]
    poller._on_frontier_state(None)
    assert poller._replay_task is not None
    await poller._replay_task
    assert is_feishu_realtime_stream_healthy() is True

    poller._on_frontier_state(RuntimeError("ws closed"))
    assert is_feishu_realtime_stream_healthy() is False
    poller._frontier_task = None


@pytest.mark.asyncio
async def test_c3_r1_probe_a_and_b_strict_fallback_identity_matching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C3-R1 regression: failed watch delivery must not leak watch eligibility to ordinary groups or overwrite aliases across chats."""
    from claude_hub.services.demand_patrol.feishu_triage import _candidate

    async def fail_sink(_ev: ExternalEvent) -> bool:
        return False

    router = FeishuRealtimeEventRouter(
        config=FeishuRealtimeEventConfig(
            enabled=True,
            watch_chat_ids=frozenset({"oc_watch_A"}),
            url_patterns=(r"https://compute\.example\.com/job/\d+",),
        ),
        event_sink=fail_sink,
    )
    monkeypatch.setattr(
        "claude_hub.services.feishu_realtime_events._DEFAULT_REALTIME_ROUTER", router
    )
    pushed_a = _build_pushed_via_wire(
        msg_id="7400000000000000901",
        from_id=COLLEAGUE_WEB_UID,
        chat_id="oc_watch_A",
        nodes=[T("服务报错 https://compute.example.com/job/901")],
        create_time_s=1_760_000_901,
    )
    um_a = FeishuUserMessage(
        message_id="7400000000000000901",
        chat_id="oc_watch_A",
        sender_open_id="ou_alice",
        sender_type="user",
        msg_type="post",
        text="服务报错 https://compute.example.com/job/901",
        create_time_ms=1_760_000_901_000,
    )
    assert (
        await router.handle_pushed_message(pushed_a, um_a, owner_ids={OWNER_OPEN_ID, OWNER_WEB_UID})
        is False
    )
    assert router.pending_fallback_count == 1

    # Probe A: Same text/URL sent in an unconfigured ordinary group must NOT trigger watch-group alert
    emitted: list[ExternalEvent] = []

    async def ok_sink(ev: ExternalEvent) -> bool:
        emitted.append(ev)
        return True

    router._event_sink = ok_sink
    pushed_b = _build_pushed_via_wire(
        msg_id="7400000000000000902",
        from_id="7100000000000000009",
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[T("服务报错 https://compute.example.com/job/901")],
        create_time_s=1_760_000_902,
    )
    um_b = FeishuUserMessage(
        message_id="7400000000000000902",
        chat_id=ORDINARY_CHAT_WEB_ID,
        sender_open_id="ou_bob",
        sender_type="user",
        msg_type="post",
        text="服务报错 https://compute.example.com/job/901",
        create_time_ms=1_760_000_902_000,
    )
    assert (
        await router.handle_pushed_message(pushed_b, um_b, owner_ids={OWNER_OPEN_ID, OWNER_WEB_UID})
        is False
    )
    assert emitted == []

    # Probe B: Cross-chat / cross-sender / conflicting-alias candidate must NOT ack fallback or overwrite alias
    router2 = FeishuRealtimeEventRouter()
    router2._add_fallback_record(
        "om_known_A",
        "7400000000000000910",
        "failed_delivery",
        "Watch A",
        {"oc_watch_a"},
        "omt_t1",
        "ou_alice",
        "请看 https://compute.example.com/job/910",
        1_760_000_910_000,
        "om_known_A",
        "",
        ("https://compute.example.com/job/910",),
    )
    cand_b = _candidate(
        {
            "message_id": "om_other_B",
            "chat_id": "oc_other_B",
            "chat_type": "group",
            "thread_id": "omt_t1",
            "create_time": "1760000911000",
            "sender": {"id": "ou_bob", "name": "Bob"},
            "content": "请看 https://compute.example.com/job/910",
            "mentions": [{"id": OWNER_OPEN_ID}],
        }
    )
    router2.acknowledge_patrol_fallback(recovered_ids=["om_other_B"], recovered_candidates=[cand_b])
    assert router2.pending_fallback_count == 1
    assert router2.is_message_handled("om_other_B") is False


@pytest.mark.asyncio
async def test_c4_r1_ordinary_messages_do_not_stall_fifo_queue_or_rebuild_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C4-R1 regression: ordinary unmentioned messages must short-circuit before slow chat metadata lookup, and production poller reuses FeishuUserClient."""
    import asyncio
    import time

    from claude_hub.services.feishu_web_session.client import FeishuWebClient

    async def slow_chats(self: Any, chat_ids: list[str]) -> dict[str, Any]:
        await asyncio.sleep(3.0)
        return {}

    monkeypatch.setattr(FeishuWebClient, "chats", slow_chats)

    emitted: list[ExternalEvent] = []
    done = asyncio.Event()

    async def sink(ev: ExternalEvent) -> bool:
        emitted.append(ev)
        done.set()
        return True

    poller, svc, uc = _setup_poller(
        tmp_path,
        realtime_config=FeishuRealtimeEventConfig(
            enabled=True,
            watch_chat_ids=frozenset({PRIORITY_CHAT_OPEN_ID}),
            url_patterns=(r"https://compute\.example\.com/job/\d+",),
        ),
        event_sink=sink,
    )
    poller._active_web_transport = uc._get_web_transport()
    assert poller._active_web_transport is not None
    # Test production path where _user_client_factory is None
    svc._user_client_factory = None
    build_calls = 0

    def counting_build(_cfg: Any) -> Any:
        nonlocal build_calls
        build_calls += 1
        return uc

    monkeypatch.setattr(svc, "build_user_client", counting_build)

    ordinary_msgs = [
        _build_pushed_via_wire(
            msg_id=f"740000000000000910{i}",
            from_id=COLLEAGUE_WEB_UID,
            chat_id=ORDINARY_CHAT_WEB_ID,
            nodes=[T(f"ordinary discussion message {i}")],
            create_time_s=1_760_009_100 + i,
            at_me=False,
        )
        for i in range(5)
    ]
    urgent_at_me = _build_pushed_via_wire(
        msg_id="7400000000000009199",
        from_id=COLLEAGUE_WEB_UID,
        chat_id=ORDINARY_CHAT_WEB_ID,
        nodes=[Node(text="@Owner", at=OWNER_WEB_UID), T(" urgent production alert")],
        create_time_s=1_760_009_110,
        at_me=True,
    )
    # Pre-warm chat metadata and verify that the 5 preceding ordinary messages do not call slow_chats
    t0 = time.perf_counter()
    for m in ordinary_msgs:
        await poller._handle_frontier_pushed_web_message(m)
    # Drain the 5 ordinary messages; because none of them are @me or contain matched URLs, slow_chats(3.0s) must NOT be called!
    assert poller._realtime_queue_worker is not None
    await asyncio.wait_for(poller._realtime_queue_worker, timeout=0.5)
    elapsed_ordinary = time.perf_counter() - t0
    assert elapsed_ordinary < 0.5
    assert build_calls == 1

    # Subsequent urgent @me reuses the same cached FeishuUserClient (build_calls stays 1)
    wt = poller._cached_user_client._get_web_transport()
    from claude_hub.services.feishu_web_session.rich import WebChat

    wt._remember_chat(
        WebChat(id=ORDINARY_CHAT_WEB_ID, open_chat_id="oc_ord_chat", name="研发讨论群")
    )
    monkeypatch.setattr(
        FeishuWebClient,
        "chats",
        lambda self, cids: asyncio.sleep(0, result=dict(wt._chat_cache)),
    )
    await poller._handle_frontier_pushed_web_message(urgent_at_me)
    await asyncio.wait_for(done.wait(), timeout=0.5)
    assert len(emitted) == 1
    assert build_calls == 1


def test_has_owner_replied_and_owner_active_in_p2p_skip_describe_on_non_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    import claude_hub.services.feishu_realtime_events as events_mod
    from claude_hub.services.feishu_ai_command_models import DEFAULT_AI_COMMAND_FOOTER
    from claude_hub.services.feishu_web_session.adapter import FeishuWebUserTransport
    from claude_hub.services.feishu_web_session.client import FeishuWebClient
    from claude_hub.services.feishu_web_session.codec import encode
    from claude_hub.services.feishu_web_session.rich import (
        CHAT_GROUP,
        CHAT_P2P,
        TYPE_POST,
        WebChat,
        WebMessage,
        rich_text,
    )
    from claude_hub.services.feishu_web_session.store import FeishuWebSessionStore

    now_s = 1_760_050_000
    monkeypatch.setattr(
        events_mod, "time", SimpleNamespace(time=lambda: float(now_s), monotonic=time.monotonic)
    )

    store = FeishuWebSessionStore(path=tmp_path / "web.json", key_path=tmp_path / "web.key")
    wt = FeishuWebUserTransport(FeishuWebClient(store=store), owner_open_id=OWNER_OPEN_ID)
    other_chat_id = "7641796681683999999"
    wt._remember_chat(WebChat(id=P2P_CHAT_WEB_ID, open_chat_id="oc_p2p_target", type=CHAT_P2P))
    wt._remember_chat(WebChat(id=other_chat_id, open_chat_id="oc_other_group", type=CHAT_GROUP))
    wt.bind_sender_alias(OWNER_OPEN_ID, OWNER_WEB_UID)

    def post_msg(
        msg_id: str,
        *,
        from_id: str,
        chat_id: str,
        text: str,
        created_s: int,
        pos: int,
        recalled: bool = False,
        parent_id: str = "",
        root_id: str = "",
        thread_id: str = "",
        topic_pos: int | None = None,
    ) -> WebMessage:
        rich, _ = rich_text([[T(text)]], True)
        payload = encode("lark_entities_PostContent", {"title": "", "richText": rich})
        return WebMessage(
            id=msg_id,
            from_id=from_id,
            chat_id=chat_id,
            parent_id=parent_id,
            root_id=root_id,
            thread_id=thread_id,
            type=TYPE_POST,
            position=pos,
            topic_position=topic_pos,
            create_time_s=created_s,
            content=payload,
            recalled=recalled,
        )

    # Non-owner, recalled owner, older owner, other-chat owner, and other-topic owner messages:
    # none of these may invoke describe().
    wt._remember_msg(
        post_msg(
            "7500000000000000001",
            from_id=COLLEAGUE_WEB_UID,
            chat_id=P2P_CHAT_WEB_ID,
            text="Colleague newer message",
            created_s=now_s - 5,
            pos=10,
        )
    )
    wt._remember_msg(
        post_msg(
            "7500000000000000002",
            from_id=OWNER_WEB_UID,
            chat_id=P2P_CHAT_WEB_ID,
            text="Recalled owner reply",
            created_s=now_s - 4,
            pos=11,
            recalled=True,
        )
    )
    wt._remember_msg(
        post_msg(
            "7500000000000000003",
            from_id=OWNER_WEB_UID,
            chat_id=P2P_CHAT_WEB_ID,
            text="Stale owner message before window and target",
            created_s=now_s - 3600,
            pos=2,
        )
    )
    wt._remember_msg(
        post_msg(
            "7500000000000000004",
            from_id=OWNER_WEB_UID,
            chat_id=other_chat_id,
            text="Owner message in another chat",
            created_s=now_s - 2,
            pos=50,
        )
    )
    real_describe = events_mod.describe
    described_payloads: list[bytes] = []

    def spy_describe(typ: int, content: bytes | None, user: str = "") -> str:
        described_payloads.append(content or b"")
        return real_describe(typ, content, user)

    monkeypatch.setattr(events_mod, "describe", spy_describe)

    router = FeishuRealtimeEventRouter()
    sync_calls = 0
    real_sync = router._sync_transport_chats

    def spy_sync(web_transport: Any = None) -> None:
        nonlocal sync_calls
        sync_calls += 1
        real_sync(web_transport)

    monkeypatch.setattr(router, "_sync_transport_chats", spy_sync)

    target_mid = "7500000000000000010"
    target_ms = (now_s - 60) * 1000
    owner_ids = {OWNER_WEB_UID, OWNER_OPEN_ID}

    assert not router.has_owner_replied(
        chat_id="oc_p2p_target",
        message_id=target_mid,
        created_at_ms=target_ms,
        position=5,
        web_transport=wt,
        owner_ids=owner_ids,
    )
    assert sync_calls == 1
    assert described_payloads == []

    assert not router.owner_active_in_p2p(
        "oc_p2p_target",
        900.0,
        web_transport=wt,
        owner_ids=owner_ids,
    )
    assert sync_calls == 2
    assert described_payloads == []

    # In a group chat, an owner reply inside an unrelated topic also skips describe()
    # when checking a main-chat message.
    wt._remember_chat(
        WebChat(id=ORDINARY_CHAT_WEB_ID, open_chat_id="oc_group_target", type=CHAT_GROUP)
    )
    wt._remember_msg(
        post_msg(
            "7500000000000000005",
            from_id=OWNER_WEB_UID,
            chat_id=ORDINARY_CHAT_WEB_ID,
            text="Owner message in unrelated topic",
            created_s=now_s - 2,
            pos=12,
            root_id="7500000000000000099",
            parent_id="7500000000000000099",
            thread_id="7500000000000000099",
            topic_pos=1,
        )
    )
    assert not router.has_owner_replied(
        chat_id="oc_group_target",
        message_id=target_mid,
        created_at_ms=target_ms,
        position=5,
        web_transport=wt,
        owner_ids=owner_ids,
    )
    assert sync_calls == 3
    assert described_payloads == []

    # Candidate checks preserve /ai parent scoping and AI footer exclusion:
    # 1) /ai command on a different parent does not suppress target_mid or trigger p2p silence.
    ai_other = post_msg(
        "7500000000000000020",
        from_id=OWNER_WEB_UID,
        chat_id=P2P_CHAT_WEB_ID,
        text="/ai summarize another message",
        created_s=now_s - 10,
        pos=20,
        parent_id="7500000000000000019",
    )
    # 2) Automated AI reply footer sent under owner identity never counts as human activity.
    ai_footer = post_msg(
        "7500000000000000021",
        from_id=OWNER_WEB_UID,
        chat_id=P2P_CHAT_WEB_ID,
        text=f"Automated answer\n\n{DEFAULT_AI_COMMAND_FOOTER}",
        created_s=now_s - 9,
        pos=21,
    )
    wt._remember_msg(ai_other)
    wt._remember_msg(ai_footer)

    described_payloads.clear()
    assert not router.has_owner_replied(
        chat_id="oc_p2p_target",
        message_id=target_mid,
        created_at_ms=target_ms,
        position=5,
        web_transport=wt,
        owner_ids=owner_ids,
    )
    assert len(described_payloads) == 2
    assert not router.owner_active_in_p2p(
        "oc_p2p_target",
        900.0,
        web_transport=wt,
        owner_ids=owner_ids,
    )

    # 3) /ai command directly quoting target_mid suppresses target_mid, but still does not start p2p silence.
    ai_direct = post_msg(
        "7500000000000000022",
        from_id=OWNER_WEB_UID,
        chat_id=P2P_CHAT_WEB_ID,
        text="/ai handle this",
        created_s=now_s - 8,
        pos=22,
        parent_id=target_mid,
    )
    wt._remember_msg(ai_direct)
    assert router.has_owner_replied(
        chat_id="oc_p2p_target",
        message_id=target_mid,
        created_at_ms=target_ms,
        position=5,
        web_transport=wt,
        owner_ids=owner_ids,
    )
    assert not router.owner_active_in_p2p(
        "oc_p2p_target",
        900.0,
        web_transport=wt,
        owner_ids=owner_ids,
    )

    # 4) Genuine human owner reply in the chat satisfies both has_owner_replied and owner_active_in_p2p.
    human_reply = post_msg(
        "7500000000000000023",
        from_id=OWNER_WEB_UID,
        chat_id=P2P_CHAT_WEB_ID,
        text="Looking into it right now.",
        created_s=now_s - 7,
        pos=23,
    )
    wt._remember_msg(human_reply)
    described_payloads.clear()
    assert router.has_owner_replied(
        chat_id="oc_p2p_target",
        message_id="7500000000000000011",
        created_at_ms=target_ms,
        position=6,
        web_transport=wt,
        owner_ids=owner_ids,
    )
    assert router.owner_active_in_p2p(
        "oc_p2p_target",
        900.0,
        web_transport=wt,
        owner_ids=owner_ids,
    )
    # Only the 4 in-chat recent owner candidates (never the 5 non-candidates) were described.
    assert len(described_payloads) == 8
