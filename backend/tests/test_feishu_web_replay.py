"""Position recovery preserves numeric IDs and never checkpoints incomplete work."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from claude_hub.services.feishu_web_replay import WebPositionReplay
from claude_hub.services.feishu_web_session.rich import (
    CHAT_P2P,
    FeedCard,
    FeedPage,
    WebChat,
    WebMessage,
)


@pytest.mark.asyncio
async def test_initial_snapshot_then_replay_without_aliases(tmp_path: Path) -> None:
    chat = WebChat(id="7300000000000000010", last_position=2)
    web = SimpleNamespace(
        feed_cards=AsyncMock(
            return_value=FeedPage(cards=(FeedCard(id=chat.id),), chats={chat.id: chat})
        ),
        messages_at=AsyncMock(),
        topics=AsyncMock(return_value={}),
    )
    replay = WebPositionReplay(tmp_path / "replay.json")
    delivered = AsyncMock()
    await replay.catch_up(web, delivered)
    delivered.assert_not_awaited()
    later = WebChat(id=chat.id, last_position=4)
    web.feed_cards.return_value = FeedPage(cards=(FeedCard(id=chat.id),), chats={chat.id: later})
    web.messages_at.return_value = [
        WebMessage(id="7400000000000000003", chat_id=chat.id, position=3),
        WebMessage(id="7400000000000000004", chat_id=chat.id, position=4),
    ]
    await replay.catch_up(web, delivered)
    assert [c.args[0].message.id for c in delivered.await_args_list] == [
        "7400000000000000003",
        "7400000000000000004",
    ]
    web.messages_at.reset_mock()
    await replay.catch_up(web, delivered)
    web.messages_at.assert_not_awaited()


@pytest.mark.asyncio
async def test_incomplete_page_does_not_advance_checkpoint(tmp_path: Path) -> None:
    chat = WebChat(id="7300000000000000010", last_position=1)
    web = SimpleNamespace(
        feed_cards=AsyncMock(
            return_value=FeedPage(cards=(FeedCard(id=chat.id),), chats={chat.id: chat})
        ),
        messages_at=AsyncMock(return_value=[]),
        topics=AsyncMock(return_value={}),
    )
    replay = WebPositionReplay(tmp_path / "replay.json")
    await replay.catch_up(web, AsyncMock())
    later = WebChat(id=chat.id, last_position=2)
    web.feed_cards.return_value = FeedPage(cards=(FeedCard(id=chat.id),), chats={chat.id: later})
    with pytest.raises(ValueError, match="unsettled"):
        await replay.catch_up(web, AsyncMock())
    assert replay._load()["chats"][chat.id] == 1


@pytest.mark.asyncio
async def test_sparse_positions_advance_only_after_visible_high_water(
    tmp_path: Path,
) -> None:
    chat = WebChat(id="7300000000000000010", last_position=0)
    web = SimpleNamespace(
        feed_cards=AsyncMock(
            return_value=FeedPage(cards=(FeedCard(id=chat.id),), chats={chat.id: chat})
        ),
        messages_at=AsyncMock(),
        topics=AsyncMock(return_value={}),
    )
    replay = WebPositionReplay(tmp_path / "replay.json")
    await replay.catch_up(web, AsyncMock())
    later = WebChat(id=chat.id, last_position=3)
    web.feed_cards.return_value = FeedPage(cards=(FeedCard(id=chat.id),), chats={chat.id: later})
    web.messages_at.return_value = [
        WebMessage(id="7400000000000000001", chat_id=chat.id, position=1),
        WebMessage(id="7400000000000000003", chat_id=chat.id, position=3),
    ]
    deliver = AsyncMock()
    await replay.catch_up(web, deliver)
    assert [call.args[0].message.position for call in deliver.await_args_list] == [1, 3]
    assert replay._load()["chats"][chat.id] == 3


@pytest.mark.asyncio
async def test_known_topic_replays_numeric_messages_from_saved_position(
    tmp_path: Path,
) -> None:
    replay = WebPositionReplay(tmp_path / "replay.json")
    replay.remember_topic("7500000000000000001", "7300000000000000001", 3)
    web = SimpleNamespace(
        topics=AsyncMock(return_value={"7500000000000000001": SimpleNamespace(last=4)}),
        topic_messages=AsyncMock(
            return_value=[
                WebMessage(
                    id="7400000000000000004",
                    chat_id="7300000000000000001",
                    thread_id="7500000000000000001",
                    topic_position=4,
                )
            ]
        ),
    )
    deliver = AsyncMock()
    await replay.catch_up_topics(web, deliver)
    assert deliver.await_args is not None
    assert deliver.await_args.args[0].message.id == "7400000000000000004"
    assert replay._load()["topics"]["7500000000000000001"]["position"] == 4


@pytest.mark.asyncio
async def test_topic_replay_preserves_p2p_chat_type(tmp_path: Path) -> None:
    replay = WebPositionReplay(tmp_path / "replay.json")
    topic_id, chat_id = "7500000000000000001", "7300000000000000001"
    replay.remember_topic(topic_id, chat_id, 0, CHAT_P2P)
    web = SimpleNamespace(
        topics=AsyncMock(return_value={topic_id: SimpleNamespace(last=1)}),
        topic_messages=AsyncMock(
            return_value=[WebMessage(id="7400000000000000001", chat_id=chat_id, topic_position=1)]
        ),
    )
    deliver = AsyncMock()
    await replay.catch_up_topics(web, deliver)
    assert deliver.await_args is not None
    assert deliver.await_args.args[0].chat_type == CHAT_P2P


@pytest.mark.asyncio
async def test_known_chat_missing_from_feeds_is_queried_by_id(tmp_path: Path) -> None:
    chat_id = "7300000000000000010"
    chat = WebChat(id=chat_id, last_position=0)
    web = SimpleNamespace(
        feed_cards=AsyncMock(
            return_value=FeedPage(cards=(FeedCard(id=chat_id),), chats={chat_id: chat})
        ),
        chats=AsyncMock(),
        messages_at=AsyncMock(),
        topics=AsyncMock(return_value={}),
    )
    replay = WebPositionReplay(tmp_path / "replay.json")
    await replay.catch_up(web, AsyncMock())
    web.feed_cards.return_value = FeedPage()
    web.chats.return_value = {chat_id: WebChat(id=chat_id, last_position=1)}
    web.messages_at.return_value = [
        WebMessage(id="7400000000000000011", chat_id=chat_id, position=1)
    ]
    deliver = AsyncMock()
    await replay.catch_up(web, deliver)
    web.chats.assert_awaited_once_with([chat_id])
    assert deliver.await_args is not None
    assert deliver.await_args.args[0].message.id == "7400000000000000011"


@pytest.mark.asyncio
async def test_topic_replay_respects_server_start_position(tmp_path: Path) -> None:
    replay = WebPositionReplay(tmp_path / "replay.json")
    topic_id, chat_id = "7500000000000000001", "7300000000000000001"
    replay.remember_topic(topic_id, chat_id, -1)
    web = SimpleNamespace(
        topics=AsyncMock(return_value={topic_id: SimpleNamespace(start=4, last=4)}),
        topic_messages=AsyncMock(
            return_value=[WebMessage(id="7400000000000000004", chat_id=chat_id, topic_position=4)]
        ),
    )
    await replay.catch_up_topics(web, AsyncMock())
    web.topic_messages.assert_awaited_once_with(topic_id, chat_id, [4])


@pytest.mark.asyncio
async def test_new_empty_chat_and_empty_topic_do_not_block_replay(
    tmp_path: Path,
) -> None:
    replay = WebPositionReplay(tmp_path / "replay.json")
    chat = WebChat(id="7300000000000000070")
    web = SimpleNamespace(
        feed_cards=AsyncMock(return_value=FeedPage()),
        messages_at=AsyncMock(),
        topics=AsyncMock(),
        topic_messages=AsyncMock(),
    )
    await replay.catch_up(web, AsyncMock())
    web.feed_cards.return_value = FeedPage(cards=(FeedCard(id=chat.id),), chats={chat.id: chat})
    await replay.catch_up(web, AsyncMock())
    web.messages_at.assert_not_awaited()
    topic_id = "7500000000000000070"
    replay.remember_topic(topic_id, chat.id, 0)
    web.topics.return_value = {topic_id: SimpleNamespace(last=-1, start=1, replies=0)}
    await replay.catch_up_topics(web, AsyncMock())
    web.topic_messages.assert_not_awaited()


@pytest.mark.asyncio
async def test_delivery_failure_does_not_advance_past_failed_position(
    tmp_path: Path,
) -> None:
    chat = WebChat(id="7300000000000000020", last_position=1)
    web = SimpleNamespace(
        feed_cards=AsyncMock(
            return_value=FeedPage(cards=(FeedCard(id=chat.id),), chats={chat.id: chat})
        ),
        messages_at=AsyncMock(),
        topics=AsyncMock(return_value={}),
    )
    replay = WebPositionReplay(tmp_path / "replay.json")
    await replay.catch_up(web, AsyncMock())
    later = WebChat(id=chat.id, last_position=3)
    web.feed_cards.return_value = FeedPage(cards=(FeedCard(id=chat.id),), chats={chat.id: later})
    web.messages_at.return_value = [
        WebMessage(id="7400000000000000002", chat_id=chat.id, position=2),
        WebMessage(id="7400000000000000003", chat_id=chat.id, position=3),
    ]

    async def deliver(pushed: object) -> None:
        if pushed.message.position == 3:  # type: ignore[attr-defined]
            raise RuntimeError("delivery failed")

    with pytest.raises(RuntimeError, match="delivery failed"):
        await replay.catch_up(web, deliver)
    assert replay._load()["chats"][chat.id] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("thread", [False, True])
async def test_snapshot_discovers_old_topic_without_delivering_history(
    tmp_path: Path, thread: bool
) -> None:
    chat_id = "7300000000000000030"
    topic_id = "7500000000000000030"
    chat = WebChat(id=chat_id, thread=thread, has_last=True, last_position=1)
    root = WebMessage(id=topic_id, chat_id=chat_id, position=1)
    web = SimpleNamespace(
        feed_cards=AsyncMock(
            return_value=FeedPage(cards=(FeedCard(id=chat_id),), chats={chat_id: chat})
        ),
        messages_at=AsyncMock(
            return_value=[
                WebMessage(id="7400000000000000030", chat_id=chat_id, position=0),
                root,
            ]
        ),
        topics=AsyncMock(return_value={topic_id: SimpleNamespace(chat=chat_id, last=4, start=0)}),
        topic_messages=AsyncMock(),
    )
    replay = WebPositionReplay(tmp_path / "replay.json")
    deliver = AsyncMock()
    await replay.catch_up(web, deliver)
    deliver.assert_not_awaited()
    assert replay._load()["topics"][topic_id]["position"] == 4
    web.topics.return_value = {topic_id: SimpleNamespace(chat=chat_id, last=5, start=0)}
    web.topic_messages.return_value = [
        WebMessage(id="7400000000000000031", chat_id=chat_id, topic_position=5)
    ]
    await replay.catch_up_topics(web, deliver)
    assert deliver.await_args is not None
    assert deliver.await_args.args[0].message.id == "7400000000000000031"


@pytest.mark.asyncio
async def test_snapshot_keeps_empty_topic_for_first_offline_reply(
    tmp_path: Path,
) -> None:
    chat_id = "7300000000000000035"
    topic_id = "7500000000000000035"
    chat = WebChat(id=chat_id, thread=True, has_last=True, last_position=0)
    web = SimpleNamespace(
        feed_cards=AsyncMock(
            return_value=FeedPage(cards=(FeedCard(id=chat_id),), chats={chat_id: chat})
        ),
        messages_at=AsyncMock(return_value=[WebMessage(id=topic_id, chat_id=chat_id, position=0)]),
        topics=AsyncMock(return_value={topic_id: SimpleNamespace(chat=chat_id, last=-1, start=0)}),
        topic_messages=AsyncMock(
            return_value=[WebMessage(id="7400000000000000035", chat_id=chat_id, topic_position=0)]
        ),
    )
    replay = WebPositionReplay(tmp_path / "replay.json")
    await replay.catch_up(web, AsyncMock())
    assert replay._load()["topics"][topic_id]["position"] == -1
    web.topics.return_value = {topic_id: SimpleNamespace(chat=chat_id, last=0, start=0)}
    deliver = AsyncMock()
    await replay.catch_up_topics(web, deliver)
    assert deliver.await_args is not None
    assert deliver.await_args.args[0].message.id == "7400000000000000035"


@pytest.mark.asyncio
async def test_topic_registered_during_snapshot_uses_snapshot_baseline(
    tmp_path: Path,
) -> None:
    chat_id, topic_id = "7300000000000000036", "7500000000000000036"
    chat = WebChat(id=chat_id, thread=True, has_last=True, last_position=0)
    entered, release = asyncio.Event(), asyncio.Event()

    async def messages_at(_chat_id: str, _positions: list[int]) -> list[WebMessage]:
        entered.set()
        await release.wait()
        return [WebMessage(id=topic_id, chat_id=chat_id, position=0)]

    web = SimpleNamespace(
        feed_cards=AsyncMock(
            return_value=FeedPage(cards=(FeedCard(id=chat_id),), chats={chat_id: chat})
        ),
        messages_at=messages_at,
        topics=AsyncMock(return_value={topic_id: SimpleNamespace(chat=chat_id, last=4)}),
    )
    replay = WebPositionReplay(tmp_path / "replay.json")
    snapshot = asyncio.create_task(replay.catch_up(web, AsyncMock()))
    await asyncio.wait_for(entered.wait(), 2)
    assert replay.remember_topic(topic_id, chat_id, -1)
    release.set()
    await snapshot
    assert replay._load()["topics"][topic_id]["position"] == 4


@pytest.mark.asyncio
async def test_live_checkpoint_advances_only_contiguous_positions(
    tmp_path: Path,
) -> None:
    chat = WebChat(id="7300000000000000050", last_position=0)
    web = SimpleNamespace(
        feed_cards=AsyncMock(
            return_value=FeedPage(cards=(FeedCard(id=chat.id),), chats={chat.id: chat})
        )
    )
    replay = WebPositionReplay(tmp_path / "replay.json")
    await replay.catch_up(web, AsyncMock())
    second = WebMessage(id="7400000000000000052", chat_id=chat.id, position=1)
    first = WebMessage(id="7400000000000000051", chat_id=chat.id, position=0)
    replay.mark_handled(second)
    assert replay._load()["chats"][chat.id] == -1
    replay.mark_handled(first)
    assert replay._load()["chats"][chat.id] == 0
    replay.mark_handled(second)
    assert replay._load()["chats"][chat.id] == 1


@pytest.mark.asyncio
async def test_topic_reply_does_not_advance_main_chat_position(tmp_path: Path) -> None:
    chat = WebChat(id="7300000000000000050", last_position=0)
    web = SimpleNamespace(
        feed_cards=AsyncMock(
            return_value=FeedPage(cards=(FeedCard(id=chat.id),), chats={chat.id: chat})
        )
    )
    replay = WebPositionReplay(tmp_path / "replay.json")
    await replay.catch_up(web, AsyncMock())
    replay.mark_handled(
        WebMessage(id="7400000000000000051", chat_id=chat.id, position=1, topic_position=1)
    )
    assert replay._load()["chats"][chat.id] == -1


@pytest.mark.asyncio
async def test_write_failure_does_not_poison_cached_topic_or_checkpoint_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import claude_hub.services.feishu_web_replay as replay_mod

    chat = WebChat(id="7300000000000000050", last_position=0)
    web = SimpleNamespace(
        feed_cards=AsyncMock(
            return_value=FeedPage(cards=(FeedCard(id=chat.id),), chats={chat.id: chat})
        )
    )
    replay = WebPositionReplay(tmp_path / "replay.json")
    await replay.catch_up(web, AsyncMock())

    real_write = replay_mod.write_document
    should_fail = True

    def flaky_write(path: Path, payload: dict) -> None:
        if should_fail:
            raise OSError("simulated disk/SQLite commit failure")
        real_write(path, payload)

    monkeypatch.setattr(replay_mod, "write_document", flaky_write)

    with pytest.raises(OSError):
        replay.remember_topic("7500000000000000001", chat.id, 10)
    with pytest.raises(OSError):
        replay.mark_handled(WebMessage(id="7400000000000000051", chat_id=chat.id, position=0))

    should_fail = False
    assert replay.remember_topic("7500000000000000001", chat.id, 10) is True
    assert replay._load()["topics"]["7500000000000000001"]["position"] == 10

    replay.mark_handled(WebMessage(id="7400000000000000051", chat_id=chat.id, position=0))
    assert replay._load()["chats"][chat.id] == 0


@pytest.mark.asyncio
async def test_concurrent_catch_up_load_does_not_clobber_thread_topic_or_checkpoint_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    import claude_hub.services.feishu_web_replay as replay_mod

    chat = WebChat(id="7300000000000000050", last_position=0)
    web = SimpleNamespace(
        feed_cards=AsyncMock(
            return_value=FeedPage(cards=(FeedCard(id=chat.id),), chats={chat.id: chat})
        ),
        messages_at=AsyncMock(return_value=[]),
    )
    replay_path = tmp_path / "replay.json"
    seed = WebPositionReplay(replay_path)
    await seed.catch_up(web, AsyncMock())

    # Fresh instance with cold cache (`_cached_state is None`) to exercise
    # concurrent `catch_up() -> _load()` vs threaded `remember_topic` / `mark_handled`.
    replay = WebPositionReplay(replay_path)
    real_read = replay_mod.read_document
    read_entered = threading.Event()
    allow_read_finish = threading.Event()
    pause_first_read = True

    def controlled_read(path: Path) -> object:
        nonlocal pause_first_read
        data = real_read(path)
        if pause_first_read:
            pause_first_read = False
            read_entered.set()
            assert allow_read_finish.wait(timeout=5.0)
        return data

    monkeypatch.setattr(replay_mod, "read_document", controlled_read)

    catch_up_task = asyncio.create_task(asyncio.to_thread(replay._load))
    await asyncio.to_thread(read_entered.wait, 5.0)

    # Start concurrent thread updates while `_load()` is mid-flight holding `_state_guard`.
    topic_a_task = asyncio.create_task(
        asyncio.to_thread(replay.remember_topic, "7500000000000000010", chat.id, 3)
    )
    handled_task = asyncio.create_task(
        asyncio.to_thread(
            replay.mark_handled,
            WebMessage(id="7400000000000000051", chat_id=chat.id, position=0),
        )
    )
    await asyncio.sleep(0.02)
    allow_read_finish.set()

    await asyncio.gather(catch_up_task, topic_a_task, handled_task)
    assert await asyncio.to_thread(replay.remember_topic, "7500000000000000020", chat.id, 7)

    persisted = real_read(replay_path)
    assert set(persisted["topics"].keys()) == {
        "7500000000000000010",
        "7500000000000000020",
    }
    assert persisted["chats"][chat.id] == 0


@pytest.mark.asyncio
async def test_state_guard_acquires_session_guard_before_replay_lock_without_abba_deadlock(
    tmp_path: Path,
) -> None:
    import threading
    from collections.abc import Iterator
    from contextlib import contextmanager

    chat = WebChat(id="7300000000000000050", last_position=0)
    web = SimpleNamespace(
        feed_cards=AsyncMock(
            return_value=FeedPage(cards=(FeedCard(id=chat.id),), chats={chat.id: chat})
        ),
        messages_at=AsyncMock(return_value=[]),
    )

    session_lock = threading.RLock()
    t1_in_session = threading.Event()
    t2_waiting_session = threading.Event()

    @contextmanager
    def session_guard() -> Iterator[None]:
        with session_lock:
            yield

    replay = WebPositionReplay(tmp_path / "replay.json", guard=session_guard)
    await replay.catch_up(web, AsyncMock())

    # Simulate _settle_web_message holding the outer session_guard first,
    # then calling mark_handled while another thread enters replay._load() / remember_topic().
    def settle_worker() -> None:
        with session_guard():
            t1_in_session.set()
            assert t2_waiting_session.wait(timeout=5.0)
            replay.mark_handled(WebMessage(id="7400000000000000051", chat_id=chat.id, position=0))

    def catch_up_worker() -> None:
        assert t1_in_session.wait(timeout=5.0)
        t2_waiting_session.set()
        replay._load()
        replay.remember_topic("7500000000000000099", chat.id, 5)

    await asyncio.wait_for(
        asyncio.gather(
            asyncio.to_thread(settle_worker),
            asyncio.to_thread(catch_up_worker),
        ),
        timeout=5.0,
    )
    loaded = replay._load()
    assert loaded["chats"][chat.id] == 0
    assert loaded["topics"]["7500000000000000099"]["position"] == 5
