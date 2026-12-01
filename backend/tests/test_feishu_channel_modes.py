"""Serving modes (``single`` vs ``per_channel``), multi-binding model, and auto-provisioning."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from claude_hub.api import feishu_bot as bot_api
from claude_hub.main import app
from claude_hub.models import AgentType, SessionKind
from claude_hub.services.bot_pool.common import (
    _STATE_VERSION,
    BOT_MODE_PER_CHANNEL,
    BOT_MODE_SINGLE,
    MAX_CHANNELS_PER_BOT,
    OWNER_KIND_LOCAL,
    OWNER_KIND_OAUTH,
    FeishuBotInvalidValue,
    FeishuBotModeSwitchBlocked,
    FeishuChatOccupied,
    FeishuPairingMismatch,
    FeishuPoolFull,
    OwnerIdentity,
)
from claude_hub.services.feishu_auto_chat import (
    FeishuAutoChatCreator,
    format_dm_tab_name,
    format_group_tab_name,
)
from claude_hub.services.feishu_bot import (
    FeishuBotClient,
    FeishuBotConfig,
    FeishuMessageDedupStore,
)
from claude_hub.services.feishu_bot_pool import FeishuBotPoolStore
from claude_hub.services.local_storage import read_document, write_document

OWNER = OwnerIdentity(open_id="ou-owner", email="owner@example.test", kind=OWNER_KIND_OAUTH)
LOCAL = OwnerIdentity(open_id="local", email="local@localhost", kind=OWNER_KIND_LOCAL)


class Clock:
    def __init__(self, value: float = 1_700_000_000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


@pytest.fixture(autouse=True)
def block_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("a test attempted a real outbound HTTP request")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked, raising=True)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked, raising=True)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def pool(tmp_path: Path, clock: Clock) -> FeishuBotPoolStore:
    return FeishuBotPoolStore(
        path=tmp_path / "secrets" / "feishu_bot_pool.json",
        legacy_path=tmp_path / "secrets" / "feishu_bot.json",
        now=clock,
    )


def _config(app_id: str = "app-1") -> FeishuBotConfig:
    return FeishuBotConfig(app_id=app_id, app_secret=f"secret-{app_id}")


class FakeTabManager:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.fail_create = False

    async def create_tab(
        self,
        *,
        name: str,
        session_kind: SessionKind = SessionKind.CHAT,
        agent_type: AgentType = AgentType.CLAUDE,
        cwd: str | None = None,
        **kwargs: Any,
    ) -> Any:
        if self.fail_create:
            raise RuntimeError("tab limit reached")
        tab_id = f"auto-tab-{len(self.created) + 1}"
        record = {
            "id": tab_id,
            "name": name,
            "session_kind": session_kind,
            "agent_type": agent_type,
            "cwd": cwd,
            **kwargs,
        }
        self.created.append(record)
        return SimpleNamespace(id=tab_id, name=name)

    async def delete_tab(self, tab_id: str) -> bool:
        self.deleted.append(tab_id)
        return True


class _Wire:
    def __init__(self) -> None:
        self.replies: list[dict[str, Any]] = []
        self.pushes: list[tuple[str, dict[str, Any]]] = []
        self.chats: dict[str, dict[str, Any]] = {}
        self.sent_sequence = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "t-1", "expire": 7200}
            )
        if request.url.path == "/open-apis/bot/v3/info/":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "bot": {
                        "app_name": "Test Bot",
                        "avatar_url": "https://example.test/bot.png",
                        "open_id": "ou-current-bot",
                    },
                },
            )
        if request.method == "POST" and request.url.path == "/open-apis/im/v1/messages":
            body = json.loads(request.content)
            self.pushes.append((body["receive_id"], body))
            return httpx.Response(200, json={"code": 0})
        if request.url.path.endswith("/reply"):
            self.replies.append(json.loads(request.content))
            self.sent_sequence += 1
            return httpx.Response(
                200, json={"code": 0, "data": {"message_id": f"om-sent-{self.sent_sequence}"}}
            )
        if request.method == "GET" and request.url.path.startswith("/open-apis/im/v1/chats/"):
            chat_id = request.url.path.split("/")[-1]
            info = self.chats.get(chat_id)
            if info is None:
                return httpx.Response(404, json={"code": 230002, "msg": "no chat"})
            return httpx.Response(200, json={"code": 0, "data": info})
        if request.method == "POST" and request.url.path.endswith("/reactions"):
            return httpx.Response(200, json={"code": 0, "data": {"reaction_id": "react-1"}})
        if request.method == "DELETE" and "/reactions/" in request.url.path:
            return httpx.Response(200, json={"code": 0})
        return httpx.Response(404, json={"code": 1})

    def reply_texts(self) -> list[str]:
        texts: list[str] = []
        for item in self.replies:
            content = json.loads(item["content"])
            if item["msg_type"] == "text":
                texts.append(content["text"])
            else:
                texts.append(content["zh_cn"]["content"][0][0]["text"])
        return texts


@pytest.fixture
def env_api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: Clock):
    wire = _Wire()

    def client_factory(config: FeishuBotConfig, client: httpx.AsyncClient | None = None):
        return FeishuBotClient(
            config,
            client=httpx.AsyncClient(
                transport=httpx.MockTransport(wire.handler),
                base_url=config.api_base_url,
            ),
        )

    store = FeishuBotPoolStore(
        path=tmp_path / "secrets" / "feishu_bot_pool.json",
        legacy_path=tmp_path / "secrets" / "feishu_bot.json",
        now=clock,
    )
    tabs = FakeTabManager()
    auto_chat = FeishuAutoChatCreator(manager=tabs, now=clock)

    monkeypatch.setattr(bot_api, "FeishuBotClient", client_factory)
    monkeypatch.setattr(bot_api, "_pool", store)
    monkeypatch.setattr(
        bot_api,
        "_dedup",
        FeishuMessageDedupStore(path=tmp_path / "feishu_bot_dedup.json", now=clock),
    )
    monkeypatch.setattr(bot_api, "_bot_gates", {})
    monkeypatch.setattr(bot_api, "_tab_dispatch_queues", {})
    monkeypatch.setattr(bot_api, "_MESSAGE_COALESCE_QUIET_SECONDS", 0.01)
    monkeypatch.setattr(bot_api, "_MESSAGE_COALESCE_MAX_WAIT_SECONDS", 0.04)
    monkeypatch.setattr(bot_api, "_validate_bind_target", lambda tab_id, workspace_id: None)
    monkeypatch.setattr(bot_api, "_now", clock)
    monkeypatch.setattr(bot_api, "_create_gate", asyncio.Lock())
    monkeypatch.setattr(bot_api, "ttyd_manager", tabs)
    monkeypatch.setattr(bot_api, "_auto_chat", auto_chat)
    client = TestClient(app)
    try:
        yield SimpleNamespace(
            client=client,
            pool=store,
            wire=wire,
            tabs=tabs,
            auto_chat=auto_chat,
        )
    finally:
        client.close()


def _sdk_dm(
    app_id: str,
    text: str,
    now: float,
    *,
    message_id: str,
    chat_id: str,
    sender_open_id: str,
) -> Any:
    return SimpleNamespace(
        header=SimpleNamespace(event_id=f"ev-{message_id}", app_id=app_id),
        event=SimpleNamespace(
            sender=SimpleNamespace(
                sender_type="user", sender_id=SimpleNamespace(open_id=sender_open_id)
            ),
            message=SimpleNamespace(
                chat_type="p2p",
                message_type="text",
                message_id=message_id,
                create_time=str(int(now * 1000)),
                chat_id=chat_id,
                thread_id=None,
                parent_id=None,
                root_id=None,
                mentions=[],
                content=json.dumps({"text": text}),
            ),
        ),
    )


# --------------------------------------------------- 1. model & migration


def test_v3_single_binding_migrates_to_v4_bindings_list_and_tolerates_missing_keys(
    tmp_path: Path, clock: Clock
) -> None:
    assert _STATE_VERSION == 4
    path = tmp_path / "secrets" / "feishu_bot_pool.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": 3,
                "pool_revision": 2,
                "bots": {
                    "bot-v3": {
                        "bot_id": "bot-v3",
                        "name": "Legacy V3",
                        "app_id": "app-v3",
                        "credentials": {"app_secret": "sec-v3"},
                        "enabled": True,
                        "revision": 4,
                        "generation": 1,
                        "created_at": 100.0,
                        "updated_at": 100.0,
                        "pending": {},
                        "claims": {},
                        "binding": {
                            "pairing_id": "pair-v3",
                            "tab_id": "tab-v3",
                            "workspace_id": None,
                            "sender_open_id": "ou-v3",
                            "chat_id": "oc-v3",
                            "created_at": 100.0,
                            "generation": 1,
                            "owner_kind": "local",
                            "owner_open_id": "local",
                            "owner_email": "local@localhost",
                        },
                    },
                    "bot-bare": {
                        "bot_id": "bot-bare",
                        "name": "Bare",
                        "app_id": "app-bare",
                        "credentials": {"app_secret": "sec-bare"},
                        "enabled": True,
                        "revision": 1,
                        "generation": 0,
                        "created_at": 100.0,
                        "updated_at": 100.0,
                        "pending": {},
                        "claims": {},
                    },
                },
                "rate_limits": {},
            }
        ),
        encoding="utf-8",
    )
    store = FeishuBotPoolStore(
        path=path, legacy_path=tmp_path / "secrets" / "feishu_bot.json", now=clock
    )
    snap = store.snapshot({})
    v3_entry = snap.get("bot-v3")
    assert v3_entry is not None
    assert v3_entry.mode == BOT_MODE_SINGLE
    assert len(v3_entry.bindings) == 1
    assert v3_entry.binding == v3_entry.bindings[0]
    assert v3_entry.binding is not None
    assert v3_entry.binding.pairing_id == "pair-v3"

    bare_entry = snap.get("bot-bare")
    assert bare_entry is not None
    assert bare_entry.mode == BOT_MODE_SINGLE
    assert bare_entry.bindings == ()
    assert bare_entry.binding is None

    # Writing back commits v4 format with `bindings` and no `binding` key.
    store.update_bot("bot-bare", expected_revision=1, name="Bare Renamed", environ={})
    persisted = read_document(path)
    assert persisted["version"] == 4
    assert "binding" not in persisted["bots"]["bot-v3"]
    assert len(persisted["bots"]["bot-v3"]["bindings"]) == 1
    assert persisted["bots"]["bot-v3"]["mode"] == "single"
    assert persisted["bots"]["bot-bare"]["bindings"] == []
    assert persisted["bots"]["bot-bare"]["mode"] == "single"


def test_bindings_order_is_deterministic_oldest_first_and_binding_is_first_projection(
    pool: FeishuBotPoolStore, clock: Clock
) -> None:
    bot_id = pool.create_bot(name="Multi", config=_config("app-1"), environ={})
    entry = pool.snapshot({}).get(bot_id)
    assert entry is not None
    pool.update_bot(bot_id, expected_revision=entry.revision, mode=BOT_MODE_PER_CHANNEL, environ={})

    first = pool.bind_p2p(
        bot_id,
        owner=LOCAL,
        tab_id="tab-1",
        workspace_id=None,
        sender_open_id="ou-1",
        chat_id="oc-1",
        environ={},
    )
    clock.advance(10)
    mid_entry = pool.snapshot({}).get(bot_id)
    assert mid_entry is not None
    second = pool.bind_group(
        bot_id,
        owner=LOCAL,
        tab_id="tab-2",
        workspace_id=None,
        chat_id="oc-group-2",
        chat_name="Group Two",
        expected_revision=mid_entry.revision,
        environ={},
    )
    clock.advance(10)
    third = pool.bind_p2p(
        bot_id,
        owner=LOCAL,
        tab_id="tab-3",
        workspace_id=None,
        sender_open_id="ou-3",
        chat_id="oc-3",
        environ={},
    )

    current = pool.snapshot({}).get(bot_id)
    assert current is not None
    assert [b.pairing_id for b in current.bindings] == [
        first.pairing_id,
        second.pairing_id,
        third.pairing_id,
    ]
    assert current.binding == first


# ------------------------------------------------ 2. caps, uniqueness, routing


def test_per_channel_caps_uniqueness_and_routing_over_list(
    pool: FeishuBotPoolStore, clock: Clock
) -> None:
    bot_a = pool.create_bot(name="Bot A", config=_config("app-a"), environ={})
    bot_b = pool.create_bot(name="Bot B", config=_config("app-b"), environ={})
    pool.update_bot(bot_a, expected_revision=0, mode=BOT_MODE_PER_CHANNEL, environ={})
    pool.update_bot(bot_b, expected_revision=0, mode=BOT_MODE_PER_CHANNEL, environ={})

    for idx in range(MAX_CHANNELS_PER_BOT - 1):
        pool.bind_p2p(
            bot_a,
            owner=LOCAL,
            tab_id=f"tab-p2p-{idx}",
            workspace_id=None,
            sender_open_id=f"ou-user-{idx}",
            chat_id=f"oc-p2p-{idx}",
            environ={},
        )
    bot_a_entry = pool.snapshot({}).get(bot_a)
    assert bot_a_entry is not None
    pool.bind_group(
        bot_a,
        owner=LOCAL,
        tab_id="tab-group-7",
        workspace_id=None,
        chat_id="oc-group-7",
        chat_name="Seven",
        expected_revision=bot_a_entry.revision,
        environ={},
    )
    bot_a_full = pool.snapshot({}).get(bot_a)
    assert bot_a_full is not None
    assert len(bot_a_full.bindings) == MAX_CHANNELS_PER_BOT

    # 9th channel on the same Bot is rejected with FeishuPoolFull.
    with pytest.raises(FeishuPoolFull):
        pool.bind_p2p(
            bot_a,
            owner=LOCAL,
            tab_id="tab-overflow",
            workspace_id=None,
            sender_open_id="ou-user-overflow",
            chat_id="oc-overflow",
            environ={},
        )

    # Reusing a tab_id or chat_id on another Bot is rejected with FeishuChatOccupied.
    with pytest.raises(FeishuChatOccupied):
        pool.bind_p2p(
            bot_b,
            owner=LOCAL,
            tab_id="tab-p2p-3",
            workspace_id=None,
            sender_open_id="ou-other",
            chat_id="oc-fresh",
            environ={},
        )
    with pytest.raises(FeishuChatOccupied):
        pool.bind_p2p(
            bot_b,
            owner=LOCAL,
            tab_id="tab-fresh",
            workspace_id=None,
            sender_open_id="ou-other",
            chat_id="oc-p2p-3",
            environ={},
        )

    # Routing resolves each p2p and group channel across the list.
    for idx in range(MAX_CHANNELS_PER_BOT - 1):
        matched_p2p = pool.routed_binding(
            bot_a, sender_open_id=f"ou-user-{idx}", chat_id=f"oc-p2p-{idx}", environ={}
        )
        assert matched_p2p is not None and matched_p2p.tab_id == f"tab-p2p-{idx}"
        by_sender = pool.routed_binding_for_sender(
            bot_a, sender_open_id=f"ou-user-{idx}", environ={}
        )
        assert by_sender is not None and by_sender.tab_id == f"tab-p2p-{idx}"
        assert pool.routed_binding_for_chat(bot_a, chat_id=f"oc-p2p-{idx}", environ={}) is None

    matched_group = pool.routed_binding_for_chat(bot_a, chat_id="oc-group-7", environ={})
    assert matched_group is not None and matched_group.tab_id == "tab-group-7"
    assert (
        pool.routed_binding(bot_a, sender_open_id="local", chat_id="oc-group-7", environ={}) is None
    )


def test_drop_and_release_binding_by_pairing_id_keep_sibling_channels(
    pool: FeishuBotPoolStore,
) -> None:
    bot_id = pool.create_bot(name="Multi", config=_config("app-1"), environ={})
    pool.update_bot(bot_id, expected_revision=0, mode=BOT_MODE_PER_CHANNEL, environ={})
    b1 = pool.bind_p2p(
        bot_id,
        owner=LOCAL,
        tab_id="tab-1",
        workspace_id=None,
        sender_open_id="ou-1",
        chat_id="oc-1",
        environ={},
    )
    b2 = pool.bind_p2p(
        bot_id,
        owner=LOCAL,
        tab_id="tab-2",
        workspace_id=None,
        sender_open_id="ou-2",
        chat_id="oc-2",
        environ={},
    )
    b3 = pool.bind_p2p(
        bot_id,
        owner=LOCAL,
        tab_id="tab-3",
        workspace_id=None,
        sender_open_id="ou-3",
        chat_id="oc-3",
        environ={},
    )

    assert pool.drop_binding(bot_id, b2.pairing_id) is True
    entry = pool.snapshot({}).get(bot_id)
    assert entry is not None
    assert [b.pairing_id for b in entry.bindings] == [b1.pairing_id, b3.pairing_id]

    released = pool.release_binding(
        bot_id,
        expected_revision=entry.revision,
        pairing_id=b1.pairing_id,
        environ={},
    )
    assert released is not None and released.pairing_id == b1.pairing_id
    entry = pool.snapshot({}).get(bot_id)
    assert entry is not None
    assert [b.pairing_id for b in entry.bindings] == [b3.pairing_id]
    assert pool.routed_binding(bot_id, sender_open_id="ou-3", chat_id="oc-3", environ={}) == b3


# ----------------------------------------- 3. admin API mode switch & group bind


def test_patch_bot_mode_switch_requires_no_active_bindings(env_api) -> None:
    bot_id = env_api.pool.create_bot(name="One", config=_config("app-1"), environ={})
    entry = env_api.pool.snapshot({}).get(bot_id)
    assert entry is not None and entry.mode == BOT_MODE_SINGLE

    # Switch single -> per_channel when unbound succeeds.
    res = env_api.client.patch(
        f"/api/feishu/bot/bots/{bot_id}",
        json={"mode": "per_channel", "expected_revision": entry.revision},
    )
    assert res.status_code == 200
    bot_summary = res.json()["bots"][0]
    assert bot_summary["mode"] == "per_channel"
    assert bot_summary["bindings"] == []
    assert bot_summary["binding"] is None

    # Bind one channel, then attempt to switch back to single -> 409.
    env_api.pool.bind_p2p(
        bot_id,
        owner=LOCAL,
        tab_id="tab-1",
        workspace_id=None,
        sender_open_id="ou-1",
        chat_id="oc-1",
        environ={},
    )
    bound_entry = env_api.pool.snapshot({}).get(bot_id)
    assert bound_entry is not None
    blocked = env_api.client.patch(
        f"/api/feishu/bot/bots/{bot_id}",
        json={"mode": "single", "expected_revision": bound_entry.revision},
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == "bot_has_active_bindings"

    # Also blocked at the store layer directly.
    with pytest.raises(FeishuBotModeSwitchBlocked):
        env_api.pool.update_bot(
            bot_id,
            expected_revision=bound_entry.revision,
            mode=BOT_MODE_SINGLE,
            environ={},
        )

    # Invalid mode value -> 400.
    bad_mode = env_api.client.patch(
        f"/api/feishu/bot/bots/{bot_id}",
        json={"mode": "unknown_mode", "expected_revision": bound_entry.revision},
    )
    assert bad_mode.status_code == 400


@pytest.mark.parametrize("chat_mode", ["group", "topic"])
def test_group_bind_in_per_channel_mode_auto_creates_tab_when_tab_id_omitted(
    env_api, chat_mode: str
) -> None:
    env_api.wire.chats["oc-group-alpha"] = {
        "chat_id": "oc-group-alpha",
        "name": "Alpha Squad",
        "chat_mode": chat_mode,
        "chat_type": "public",
    }
    bot_id = env_api.pool.create_bot(name="One", config=_config("app-1"), environ={})

    # In single mode, omitting tab_id is rejected with 400.
    entry = env_api.pool.snapshot({}).get(bot_id)
    assert entry is not None
    missing_tab = env_api.client.post(
        f"/api/feishu/bot/bots/{bot_id}/bindings/group",
        json={"chat_id": "oc-group-alpha", "expected_revision": entry.revision},
    )
    assert missing_tab.status_code == 400

    # Switch to per_channel mode and bind group without tab_id.
    env_api.pool.update_bot(
        bot_id, expected_revision=entry.revision, mode=BOT_MODE_PER_CHANNEL, environ={}
    )
    entry = env_api.pool.snapshot({}).get(bot_id)
    assert entry is not None
    res = env_api.client.post(
        f"/api/feishu/bot/bots/{bot_id}/bindings/group",
        json={"chat_id": "oc-group-alpha", "expected_revision": entry.revision},
    )
    assert res.status_code == 200
    assert len(env_api.tabs.created) == 1
    assert env_api.tabs.created[0]["name"] == "Feishu · Alpha Squad"
    assert env_api.tabs.created[0]["session_kind"] == SessionKind.CHAT

    bot_summary = res.json()["bots"][0]
    assert bot_summary["mode"] == "per_channel"
    assert len(bot_summary["bindings"]) == 1
    assert bot_summary["bindings"][0]["tab_id"] == "auto-tab-1"
    assert bot_summary["bindings"][0]["chat_type"] == "group"
    assert bot_summary["bindings"][0]["chat_name"] == "Alpha Squad"
    assert bot_summary["binding"] == bot_summary["bindings"][0]


# ------------------------------------ 4. per_channel DM auto-provisioning


def test_tab_naming_helpers() -> None:
    assert format_dm_tab_name("ou_1234567890abcd") == "Feishu · DM ou…abcd"
    assert format_group_tab_name("Core Platform", "oc_1") == "Feishu · Core Platform"


def test_per_channel_dm_auto_provisions_tab_and_enforces_cooldown_and_caps(
    env_api, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        bot_id = env_api.pool.create_bot(
            name="One",
            config=_config("app-1"),
            feishu_name="Test Bot",
            feishu_open_id="ou-current-bot",
            environ={},
        )
        env_api.pool.update_bot(bot_id, expected_revision=0, mode=BOT_MODE_PER_CHANNEL, environ={})

        dispatched: list[tuple[str, str]] = []

        async def fake_dispatch(
            tab_id: str,
            _text: str,
            _turn_id: str,
            *,
            admission_guard: Any,
            visible_text: str,
            **_kwargs: Any,
        ) -> str:
            async with admission_guard():
                dispatched.append((tab_id, visible_text))
            return f"ack:{visible_text}"

        monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", fake_dispatch)

        # 1. First DM from Alice auto-creates a Chat tab and dispatches the message.
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_dm(
                "app-1",
                "hello from alice",
                clock.value,
                message_id="om-alice-1",
                chat_id="oc-alice",
                sender_open_id="ou_11112222abcd",
            ),
        )
        assert len(env_api.tabs.created) == 1
        assert env_api.tabs.created[0]["name"] == "Feishu · DM ou…abcd"
        assert dispatched == [("auto-tab-1", "hello from alice")]
        assert env_api.wire.reply_texts()[-1] == "ack:hello from alice"

        # 2. Follow-up from Alice in the same DM reuses auto-tab-1 without cooldown rejection.
        clock.advance(1.0)
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_dm(
                "app-1",
                "second from alice",
                clock.value,
                message_id="om-alice-2",
                chat_id="oc-alice",
                sender_open_id="ou_11112222abcd",
            ),
        )
        assert len(env_api.tabs.created) == 1
        assert dispatched[-1] == ("auto-tab-1", "second from alice")

        # 3. Same sender Alice from a different chat_id is refused (1 channel per sender per Bot).
        clock.advance(10.0)
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_dm(
                "app-1",
                "alice second chat",
                clock.value,
                message_id="om-alice-alt",
                chat_id="oc-alice-alt",
                sender_open_id="ou_11112222abcd",
            ),
        )
        assert len(env_api.tabs.created) == 1
        assert "could not open a new session" in env_api.wire.reply_texts()[-1].lower()

        # 4. New sender Bob arrives, then Charlie arrives 1s later (< 5s cooldown).
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_dm(
                "app-1",
                "hello from bob",
                clock.value,
                message_id="om-bob-1",
                chat_id="oc-bob",
                sender_open_id="ou_33334444ef01",
            ),
        )
        assert len(env_api.tabs.created) == 2
        assert env_api.tabs.created[1]["name"] == "Feishu · DM ou…ef01"

        clock.advance(1.0)
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_dm(
                "app-1",
                "hello from charlie too fast",
                clock.value,
                message_id="om-charlie-fast",
                chat_id="oc-charlie",
                sender_open_id="ou_555566669999",
            ),
        )
        assert len(env_api.tabs.created) == 2
        assert "could not open a new session" in env_api.wire.reply_texts()[-1].lower()

        # 5. After 5s cooldown elapses, Charlie and remaining senders up to MAX_CHANNELS_PER_BOT succeed.
        for idx in range(2, MAX_CHANNELS_PER_BOT):
            clock.advance(6.0)
            await bot_api._handle_sdk_event(
                bot_id,
                _sdk_dm(
                    "app-1",
                    f"hello {idx}",
                    clock.value,
                    message_id=f"om-u-{idx}",
                    chat_id=f"oc-u-{idx}",
                    sender_open_id=f"ou_user_{idx:04d}",
                ),
            )
        assert len(env_api.tabs.created) == MAX_CHANNELS_PER_BOT
        assert len(env_api.pool.snapshot({}).get(bot_id).bindings) == MAX_CHANNELS_PER_BOT

        # 6. 9th sender exceeds MAX_CHANNELS_PER_BOT and gets the English rejection reply.
        clock.advance(6.0)
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_dm(
                "app-1",
                "hello 9th",
                clock.value,
                message_id="om-u-overflow",
                chat_id="oc-u-overflow",
                sender_open_id="ou_user_9999",
            ),
        )
        assert len(env_api.tabs.created) == MAX_CHANNELS_PER_BOT
        assert "could not open a new session" in env_api.wire.reply_texts()[-1].lower()

        # 7. push_to_tab reaches any bound channel tab in the list, not just the first.
        assert await bot_api.push_to_tab("auto-tab-2", "Notice for Bob")
        assert env_api.wire.pushes[-1][0] == "oc-bob"

    asyncio.run(scenario())


def _sdk_group_mention(
    app_id: str,
    text: str,
    now: float,
    *,
    message_id: str,
    chat_id: str,
    sender_open_id: str,
    mentioned_bot_open_id: str = "ou-current-bot",
) -> Any:
    return SimpleNamespace(
        header=SimpleNamespace(event_id=f"ev-{message_id}", app_id=app_id),
        event=SimpleNamespace(
            sender=SimpleNamespace(
                sender_type="user", sender_id=SimpleNamespace(open_id=sender_open_id)
            ),
            message=SimpleNamespace(
                chat_type="group",
                message_type="text",
                message_id=message_id,
                create_time=str(int(now * 1000)),
                chat_id=chat_id,
                thread_id=None,
                parent_id=None,
                root_id=None,
                mentions=[
                    SimpleNamespace(
                        key="@_user_1",
                        id=SimpleNamespace(open_id=mentioned_bot_open_id),
                        name="Test Bot",
                    )
                ],
                content=json.dumps({"text": f"@_user_1 {text}"}),
            ),
        ),
    )


def test_group_bind_truncates_overlong_feishu_chat_name_and_rejected_write_is_not_503(
    env_api,
) -> None:
    overlong_name = "Group-" + ("X" * 300)
    env_api.wire.chats["oc-group-long"] = {
        "chat_id": "oc-group-long",
        "name": overlong_name,
        "chat_mode": "group",
        "chat_type": "public",
    }
    bot_id = env_api.pool.create_bot(name="One", config=_config("app-1"), environ={})
    entry = env_api.pool.snapshot({}).get(bot_id)
    assert entry is not None

    # Rejected write (e.g. over-long tab_id) returns 400 invalid_bot_request, not 503.
    bad_tab = env_api.client.post(
        f"/api/feishu/bot/bots/{bot_id}/bindings/group",
        json={
            "chat_id": "oc-group-long",
            "tab_id": "t" * 300,
            "expected_revision": entry.revision,
        },
    )
    assert bad_tab.status_code == 400
    assert bad_tab.json()["detail"] == "invalid_bot_request"

    # Untrusted over-long Feishu chat_info.name is truncated to 128 chars and succeeds.
    ok = env_api.client.post(
        f"/api/feishu/bot/bots/{bot_id}/bindings/group",
        json={
            "chat_id": "oc-group-long",
            "tab_id": "tab-valid",
            "expected_revision": entry.revision,
        },
    )
    assert ok.status_code == 200
    bound = ok.json()["bots"][0]["binding"]
    assert bound is not None
    assert bound["chat_name"] == overlong_name[:128]


def test_group_mention_sender_fallback_only_in_single_mode_and_per_channel_replies_to_unbound_group(
    env_api, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        single_bot = env_api.pool.create_bot(
            name="Single",
            config=_config("app-single"),
            feishu_name="Test Bot",
            feishu_open_id="ou-current-bot",
            environ={},
        )
        env_api.pool.bind_p2p(
            single_bot,
            owner=LOCAL,
            tab_id="tab-single-alice",
            workspace_id=None,
            sender_open_id="ou-alice",
            chat_id="oc-alice-dm",
            environ={},
        )

        per_channel_bot = env_api.pool.create_bot(
            name="PerChannel",
            config=_config("app-per-channel"),
            feishu_name="Test Bot",
            feishu_open_id="ou-current-bot",
            environ={},
        )
        pc_entry = env_api.pool.snapshot({}).get(per_channel_bot)
        assert pc_entry is not None
        env_api.pool.update_bot(
            per_channel_bot,
            expected_revision=pc_entry.revision,
            mode=BOT_MODE_PER_CHANNEL,
            environ={},
        )
        env_api.pool.bind_p2p(
            per_channel_bot,
            owner=LOCAL,
            tab_id="tab-pc-alice-dm",
            workspace_id=None,
            sender_open_id="ou-alice",
            chat_id="oc-pc-alice-dm",
            environ={},
        )
        pc_entry = env_api.pool.snapshot({}).get(per_channel_bot)
        assert pc_entry is not None
        env_api.pool.bind_group(
            per_channel_bot,
            owner=LOCAL,
            tab_id="tab-pc-bound-group",
            workspace_id=None,
            chat_id="oc-bound-group",
            chat_name="Bound Group",
            expected_revision=pc_entry.revision,
            environ={},
        )

        dispatched: list[tuple[str, str]] = []

        async def fake_dispatch(
            tab_id: str,
            _text: str,
            _turn_id: str,
            *,
            admission_guard: Any,
            visible_text: str,
            **_kwargs: Any,
        ) -> str:
            async with admission_guard():
                dispatched.append((tab_id, visible_text))
            return f"ack:{visible_text}"

        monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", fake_dispatch)

        # Direct _route_binding checks across both modes.
        unbound_group_event = bot_api.message_event_from_sdk(
            _sdk_group_mention(
                "app-single",
                "probe",
                clock.value,
                message_id="om-probe-1",
                chat_id="oc-unbound-group",
                sender_open_id="ou-alice",
            ),
            expected_app_id="app-single",
            expected_bot_open_id="ou-current-bot",
        )
        assert unbound_group_event is not None
        single_routed = bot_api._route_binding(single_bot, unbound_group_event)
        assert single_routed is not None and single_routed.tab_id == "tab-single-alice"
        assert bot_api._route_binding(per_channel_bot, unbound_group_event) is None

        bound_group_event = bot_api.message_event_from_sdk(
            _sdk_group_mention(
                "app-per-channel",
                "probe",
                clock.value,
                message_id="om-probe-2",
                chat_id="oc-bound-group",
                sender_open_id="ou-bob",
            ),
            expected_app_id="app-per-channel",
            expected_bot_open_id="ou-current-bot",
        )
        assert bound_group_event is not None
        pc_group_routed = bot_api._route_binding(per_channel_bot, bound_group_event)
        assert pc_group_routed is not None and pc_group_routed.tab_id == "tab-pc-bound-group"

        # In single mode, Alice's mention in an unbound group falls back to her DM tab.
        await bot_api._handle_sdk_event(
            single_bot,
            _sdk_group_mention(
                "app-single",
                "from single group",
                clock.value,
                message_id="om-single-grp",
                chat_id="oc-unbound-group",
                sender_open_id="ou-alice",
            ),
        )
        assert dispatched == [("tab-single-alice", "from single group")]

        # In per_channel mode, Alice's mention in an unbound group does NOT fall back
        # to her private DM tab; it replies telling the operator to bind the group.
        await bot_api._handle_sdk_event(
            per_channel_bot,
            _sdk_group_mention(
                "app-per-channel",
                "from unbound group",
                clock.value,
                message_id="om-pc-unbound-grp",
                chat_id="oc-unbound-group",
                sender_open_id="ou-alice",
            ),
        )
        assert dispatched == [("tab-single-alice", "from single group")]
        assert "not bound" in env_api.wire.reply_texts()[-1].lower()

        # In per_channel mode, a mention in a bound group routes to that group's tab.
        await bot_api._handle_sdk_event(
            per_channel_bot,
            _sdk_group_mention(
                "app-per-channel",
                "from bound group",
                clock.value,
                message_id="om-pc-bound-grp",
                chat_id="oc-bound-group",
                sender_open_id="ou-bob",
            ),
        )
        assert dispatched[-1] == ("tab-pc-bound-group", "from bound group")

    asyncio.run(scenario())


def test_per_channel_create_tab_timeout_and_bind_failures_roll_back_cleanly(
    env_api, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_api.wire.chats["oc-group-rb"] = {
        "chat_id": "oc-group-rb",
        "name": "Rollback Group",
        "chat_mode": "group",
        "chat_type": "public",
    }
    bot_id = env_api.pool.create_bot(
        name="One",
        config=_config("app-1"),
        feishu_name="Test Bot",
        feishu_open_id="ou-current-bot",
        environ={},
    )
    env_api.pool.update_bot(bot_id, expected_revision=0, mode=BOT_MODE_PER_CHANNEL, environ={})

    # 1. FakeTabManager.fail_create on group route -> 503 chat_tab_create_failed.
    env_api.tabs.fail_create = True
    entry = env_api.pool.snapshot({}).get(bot_id)
    assert entry is not None
    res_fail_create = env_api.client.post(
        f"/api/feishu/bot/bots/{bot_id}/bindings/group",
        json={"chat_id": "oc-group-rb", "expected_revision": entry.revision},
    )
    assert res_fail_create.status_code == 503
    assert res_fail_create.json()["detail"] == "chat_tab_create_failed"
    assert env_api.tabs.created == []
    assert env_api.tabs.deleted == []
    env_api.tabs.fail_create = False

    # 2. Group route creates a tab, then bind_group raises -> tab deleted, no binding, 503.
    orig_bind_group = env_api.pool.bind_group

    def exploding_bind_group(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("simulated bind_group failure")

    monkeypatch.setattr(env_api.pool, "bind_group", exploding_bind_group)
    entry = env_api.pool.snapshot({}).get(bot_id)
    assert entry is not None
    res_rollback = env_api.client.post(
        f"/api/feishu/bot/bots/{bot_id}/bindings/group",
        json={"chat_id": "oc-group-rb", "expected_revision": entry.revision},
    )
    assert res_rollback.status_code == 503
    assert res_rollback.json()["detail"] == "chat_tab_create_failed"
    assert [t["id"] for t in env_api.tabs.created] == ["auto-tab-1"]
    assert env_api.tabs.deleted == ["auto-tab-1"]
    entry = env_api.pool.snapshot({}).get(bot_id)
    assert entry is not None and entry.bindings == ()
    monkeypatch.setattr(env_api.pool, "bind_group", orig_bind_group)

    async def dm_scenarios() -> None:
        # 3. Inbound DM creates a tab, then bind_p2p raises -> tab deleted, no binding, refusal reply.
        orig_bind_p2p = env_api.pool.bind_p2p

        def exploding_bind_p2p(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("simulated bind_p2p failure")

        monkeypatch.setattr(env_api.pool, "bind_p2p", exploding_bind_p2p)
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_dm(
                "app-1",
                "hello rollback",
                clock.value,
                message_id="om-dm-rb",
                chat_id="oc-dm-rb",
                sender_open_id="ou_12345678abcd",
            ),
        )
        assert [t["id"] for t in env_api.tabs.created] == ["auto-tab-1", "auto-tab-2"]
        assert env_api.tabs.deleted == ["auto-tab-1", "auto-tab-2"]
        entry_after = env_api.pool.snapshot({}).get(bot_id)
        assert entry_after is not None and entry_after.bindings == ()
        assert "could not open a new session" in env_api.wire.reply_texts()[-1].lower()
        monkeypatch.setattr(env_api.pool, "bind_p2p", orig_bind_p2p)

        # 4. Hung create_tab times out via _AUTO_CHAT_CREATE_TIMEOUT_SECONDS -> refusal reply.
        async def slow_create_tab(**_kwargs: Any) -> Any:
            await asyncio.sleep(5.0)
            return SimpleNamespace(id="never")

        monkeypatch.setattr(bot_api, "_AUTO_CHAT_CREATE_TIMEOUT_SECONDS", 0.02)
        monkeypatch.setattr(env_api.tabs, "create_tab", slow_create_tab)
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_dm(
                "app-1",
                "hello timeout",
                clock.value,
                message_id="om-dm-timeout",
                chat_id="oc-dm-timeout",
                sender_open_id="ou_87654321dcba",
            ),
        )
        entry_timeout = env_api.pool.snapshot({}).get(bot_id)
        assert entry_timeout is not None and entry_timeout.bindings == ()
        assert "could not open a new session" in env_api.wire.reply_texts()[-1].lower()

    asyncio.run(dm_scenarios())


def test_migration_preserves_legacy_binding_when_bindings_list_is_empty(tmp_path: Path) -> None:
    path = tmp_path / "secrets" / "feishu_bot_pool.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": 3,
                "pool_revision": 1,
                "bots": {
                    "bot-mixed": {
                        "bot_id": "bot-mixed",
                        "name": "Mixed Bot",
                        "app_id": "app-mixed",
                        "credentials": {"app_secret": "secret-mixed"},
                        "revision": 2,
                        "generation": 1,
                        "enabled": True,
                        "created_at": 1_700_000_000.0,
                        "updated_at": 1_700_000_000.0,
                        "pending": {},
                        "claims": {},
                        "bindings": [],
                        "binding": {
                            "pairing_id": "pair-preserved",
                            "owner_open_id": "ou-owner",
                            "owner_email": "owner@example.test",
                            "owner_kind": "oauth",
                            "tab_id": "tab-preserved",
                            "workspace_id": None,
                            "sender_open_id": "ou-alice",
                            "chat_id": "oc-preserved",
                            "created_at": 1_700_000_010.0,
                            "generation": 1,
                        },
                        "revoked_at": None,
                    }
                },
                "rate_limits": {},
            }
        )
    )
    store = FeishuBotPoolStore(path=path, legacy_path=tmp_path / "secrets" / "feishu_bot.json")
    entry = store.snapshot({}).get("bot-mixed")
    assert entry is not None
    assert len(entry.bindings) == 1
    assert entry.bindings[0].pairing_id == "pair-preserved"
    assert entry.binding == entry.bindings[0]

    # Persisting a subsequent mutation must keep the migrated binding in SQLite authority.
    store.update_bot("bot-mixed", expected_revision=entry.revision, name="Mixed Saved", environ={})
    persisted = read_document(path)
    assert isinstance(persisted, dict)
    assert "binding" not in persisted["bots"]["bot-mixed"]
    assert len(persisted["bots"]["bot-mixed"]["bindings"]) == 1
    assert persisted["bots"]["bot-mixed"]["bindings"][0]["pairing_id"] == "pair-preserved"


def test_store_writers_validate_owner_and_claim_fields_before_saving(
    pool: FeishuBotPoolStore,
) -> None:
    bot_id = pool.create_bot(name="One", config=_config("app-1"), environ={})
    entry = pool.snapshot({}).get(bot_id)
    assert entry is not None
    pool.update_bot(bot_id, expected_revision=entry.revision, mode=BOT_MODE_PER_CHANNEL, environ={})
    entry = pool.snapshot({}).get(bot_id)
    assert entry is not None
    before_doc = json.dumps(read_document(pool.path), sort_keys=True)

    bad_owners = [
        OwnerIdentity(open_id="local", email="e" * 129, kind=OWNER_KIND_LOCAL),
        OwnerIdentity(open_id="local", email="", kind="bogus"),
        OwnerIdentity(open_id="", email="", kind=OWNER_KIND_LOCAL),
        OwnerIdentity(open_id="o" * 129, email="", kind=OWNER_KIND_LOCAL),
    ]
    for bad_owner in bad_owners:
        with pytest.raises(FeishuBotInvalidValue):
            pool.bind_p2p(
                bot_id,
                owner=bad_owner,
                tab_id="tab-p2p",
                workspace_id=None,
                sender_open_id="ou-alice",
                chat_id="oc-alice",
                environ={},
            )
        assert json.dumps(read_document(pool.path), sort_keys=True) == before_doc
        assert pool.snapshot({}).get(bot_id) is not None

        with pytest.raises(FeishuBotInvalidValue):
            pool.bind_group(
                bot_id,
                owner=bad_owner,
                tab_id="tab-grp",
                workspace_id=None,
                chat_id="oc-grp",
                chat_name="Group",
                expected_revision=entry.revision,
                environ={},
            )
        assert json.dumps(read_document(pool.path), sort_keys=True) == before_doc
        assert pool.snapshot({}).get(bot_id) is not None

        with pytest.raises(FeishuBotInvalidValue):
            pool.issue_code(
                bot_id,
                owner=bad_owner,
                tab_id="tab-code",
                workspace_id=None,
                expected_revision=entry.revision,
                environ={},
            )
        assert json.dumps(read_document(pool.path), sort_keys=True) == before_doc
        assert pool.snapshot({}).get(bot_id) is not None

    code, _expires, _rev = pool.issue_code(
        bot_id,
        owner=LOCAL,
        tab_id="tab-claim",
        workspace_id=None,
        expected_revision=entry.revision,
        environ={},
    )
    after_issue_doc = json.dumps(read_document(pool.path), sort_keys=True)
    for bad_sender, bad_chat in [
        ("s" * 129, "oc-valid"),
        ("", "oc-valid"),
        ("ou-valid", "c" * 129),
        ("ou-valid", ""),
    ]:
        with pytest.raises(FeishuBotInvalidValue):
            pool.claim_code(
                bot_id,
                code=code,
                sender_open_id=bad_sender,
                chat_id=bad_chat,
                environ={},
            )
        assert json.dumps(read_document(pool.path), sort_keys=True) == after_issue_doc
        assert pool.snapshot({}).get(bot_id) is not None

    # The valid code was not consumed by the rejected claim_code calls.
    claim, _word = pool.claim_code(
        bot_id, code=code, sender_open_id="ou-valid", chat_id="oc-valid", environ={}
    )
    assert claim.sender_open_id == "ou-valid"


def test_per_channel_sibling_provisioning_and_mutations_keep_inflight_answer_alive(
    env_api, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When Alice's DM turn is in flight on a per_channel Bot, sibling channel
    provisioning (Bob's DM), group binding, pairing code issue/claim/mismatch/
    activate, sibling channel release/drop, and Bot rename must not stale
    Alice's EffectiveBot snapshot or drop her outbound reply."""

    async def scenario() -> None:
        bot_id = env_api.pool.create_bot(
            name="Shared Bot",
            config=_config("app-1"),
            feishu_name="Test Bot",
            feishu_open_id="ou-current-bot",
            environ={},
        )
        env_api.pool.update_bot(bot_id, expected_revision=0, mode=BOT_MODE_PER_CHANNEL, environ={})

        alice_admitted = asyncio.Event()
        release_alice = asyncio.Event()
        submitted: list[tuple[str, str]] = []

        async def fake_dispatch(
            tab_id: str,
            _text: str,
            _turn_id: str,
            *,
            admission_guard: Any,
            visible_text: str,
            **_kwargs: Any,
        ) -> str:
            async with admission_guard():
                submitted.append((tab_id, visible_text))
            if tab_id == "auto-tab-1":
                alice_admitted.set()
                await release_alice.wait()
                return "reply-for-alice"
            return "reply-for-bob"

        monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", fake_dispatch)

        alice_event = _sdk_dm(
            "app-1",
            "hello from alice",
            clock.value,
            message_id="om-alice-inflight",
            chat_id="oc-alice-dm",
            sender_open_id="ou_alice_1234",
        )
        alice_task = asyncio.create_task(bot_api._handle_sdk_event(bot_id, alice_event))
        await asyncio.wait_for(alice_admitted.wait(), timeout=2.0)

        # Advance past the 5s auto-create cooldown and let Bob auto-provision + finish.
        clock.advance(6.0)
        bob_event = _sdk_dm(
            "app-1",
            "hello from bob",
            clock.value,
            message_id="om-bob-quick",
            chat_id="oc-bob-dm",
            sender_open_id="ou_bob_5678",
        )
        await bot_api._handle_sdk_event(bot_id, bob_event)
        assert env_api.wire.reply_texts() == ["reply-for-bob"]

        # Exercise sibling group bind, pairing issue/claim/mismatch/activate,
        # sibling release/drop, and Bot rename while Alice is still in flight,
        # verifying that every mutation advances revision for CAS.
        entry = env_api.pool.snapshot({}).get(bot_id)
        assert entry is not None
        rev_before_group = entry.revision
        group_binding = env_api.pool.bind_group(
            bot_id,
            owner=LOCAL,
            tab_id="tab-sib-group",
            workspace_id=None,
            chat_id="oc-sib-group",
            chat_name="Sibling Group",
            expected_revision=rev_before_group,
            environ={},
        )
        rev_after_group = env_api.pool.effective(bot_id, {}).revision
        assert rev_after_group == rev_before_group + 1

        # Stale DELETE /pairing with pre-group revision must fail CAS with 409
        # and leave the newly bound group channel intact.
        stale_delete = env_api.client.request(
            "DELETE",
            f"/api/feishu/bot/bots/{bot_id}/pairing",
            json={"expected_revision": rev_before_group},
        )
        assert stale_delete.status_code == 409
        assert stale_delete.json()["detail"] == "bot_revision_conflict"
        assert len(env_api.pool.snapshot({}).get(bot_id).bindings) == 3  # type: ignore[union-attr]

        code, _exp, rev_after_issue = env_api.pool.issue_code(
            bot_id,
            owner=LOCAL,
            tab_id="tab-carol",
            workspace_id=None,
            expected_revision=rev_after_group,
            environ={},
        )
        assert rev_after_issue == rev_after_group + 1
        claim, word = env_api.pool.claim_code(
            bot_id, code=code, sender_open_id="ou-carol", chat_id="oc-carol-dm", environ={}
        )
        rev_after_claim = env_api.pool.effective(bot_id, {}).revision
        assert rev_after_claim == rev_after_issue + 1
        with pytest.raises(FeishuPairingMismatch):
            env_api.pool.activate_claim(
                bot_id,
                pairing_id=claim.pairing_id,
                confirm_word="WRONG9",
                actor=LOCAL,
                expected_revision=rev_after_claim,
                environ={},
            )
        rev_after_mismatch = env_api.pool.effective(bot_id, {}).revision
        assert rev_after_mismatch == rev_after_claim + 1
        carol_binding = env_api.pool.activate_claim(
            bot_id,
            pairing_id=claim.pairing_id,
            confirm_word=word,
            actor=LOCAL,
            expected_revision=rev_after_mismatch,
            environ={},
        )
        rev_after_activate = env_api.pool.effective(bot_id, {}).revision
        assert rev_after_activate == rev_after_mismatch + 1
        env_api.pool.release_binding(
            bot_id,
            expected_revision=rev_after_activate,
            pairing_id=group_binding.pairing_id,
            environ={},
        )
        rev_after_release = env_api.pool.effective(bot_id, {}).revision
        assert rev_after_release == rev_after_activate + 1
        assert env_api.pool.drop_binding(bot_id, carol_binding.pairing_id) is True
        rev_after_drop = env_api.pool.effective(bot_id, {}).revision
        assert rev_after_drop == rev_after_release + 1

        # HTTP PATCH rename advances revision and rejects a second PATCH with the stale revision.
        patch_ok = env_api.client.patch(
            f"/api/feishu/bot/bots/{bot_id}",
            json={"name": "Alice Edit", "expected_revision": rev_after_drop},
        )
        assert patch_ok.status_code == 200
        patch_stale = env_api.client.patch(
            f"/api/feishu/bot/bots/{bot_id}",
            json={"name": "Bob Stale Edit", "expected_revision": rev_after_drop},
        )
        assert patch_stale.status_code == 409
        assert patch_stale.json()["detail"] == "bot_revision_conflict"
        assert env_api.pool.snapshot({}).get(bot_id).name == "Alice Edit"  # type: ignore[union-attr]

        # Stale PUT /secrets with pre-rename revision must also fail CAS with 409.
        rotate_stale = env_api.client.put(
            f"/api/feishu/bot/bots/{bot_id}/secrets",
            json={"app_secret": "stale-rotated-secret", "expected_revision": rev_after_drop},
        )
        assert rotate_stale.status_code == 409
        assert rotate_stale.json()["detail"] == "bot_revision_conflict"

        # Now release Alice's turn: her answer must still be delivered to Feishu.
        release_alice.set()
        await asyncio.wait_for(alice_task, timeout=2.0)

        assert submitted == [
            ("auto-tab-1", "hello from alice"),
            ("auto-tab-2", "hello from bob"),
        ]
        assert env_api.wire.reply_texts() == ["reply-for-bob", "reply-for-alice"]

        # Replaying Alice's event is a duplicate no-op because her turn completed.
        await bot_api._handle_sdk_event(bot_id, alice_event)
        assert len(env_api.wire.reply_texts()) == 2

    asyncio.run(scenario())


def test_delivery_fence_refuses_rebound_channel_and_rotated_credentials(
    env_api, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1. Removing Alice's binding (while Bob remains) and rebinding Alice's
    same chat/sender to a new tab fences both a completing and a failing
    in-flight turn on Alice's old binding (zero outbound replies).
    2. Rotating the Bot's credentials fences an in-flight turn's outbound reply."""

    async def scenario() -> None:
        bot_id = env_api.pool.create_bot(
            name="Fence Bot",
            config=_config("app-1"),
            feishu_name="Test Bot",
            feishu_open_id="ou-current-bot",
            environ={},
        )
        env_api.pool.update_bot(bot_id, expected_revision=0, mode=BOT_MODE_PER_CHANNEL, environ={})
        # Bind Bob so releasing Alice does not advance Bot generation.
        env_api.pool.bind_p2p(
            bot_id,
            owner=LOCAL,
            tab_id="tab-bob-stay",
            workspace_id=None,
            sender_open_id="ou_bob_stay",
            chat_id="oc-bob-stay",
            created_at=clock.value,
            environ={},
        )

        for index, should_fail in enumerate((False, True), start=1):
            admitted = asyncio.Event()
            release_turn = asyncio.Event()
            tab_name = f"tab-alice-old-{index}"
            alice_binding = env_api.pool.bind_p2p(
                bot_id,
                owner=LOCAL,
                tab_id=tab_name,
                workspace_id=None,
                sender_open_id="ou_alice_rebind",
                chat_id="oc-alice-rebind",
                created_at=clock.value,
                environ={},
            )

            async def fake_dispatch(
                _tab_id: str,
                _text: str,
                _turn_id: str,
                *,
                admission_guard: Any,
                fail: bool = should_fail,
                admitted_ev: asyncio.Event = admitted,
                release_ev: asyncio.Event = release_turn,
                **_kwargs: Any,
            ) -> str:
                async with admission_guard():
                    pass
                admitted_ev.set()
                await release_ev.wait()
                if fail:
                    raise RuntimeError("boom after rebind")
                return "stale-reply-after-rebind"

            monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", fake_dispatch)
            event = _sdk_dm(
                "app-1",
                f"alice turn {index}",
                clock.value,
                message_id=f"om-alice-rebind-{index}",
                chat_id="oc-alice-rebind",
                sender_open_id="ou_alice_rebind",
            )
            task = asyncio.create_task(bot_api._handle_sdk_event(bot_id, event))
            await asyncio.wait_for(admitted.wait(), timeout=2.0)

            # Unbind Alice (Bob stays, so generation is unchanged) and rebind the
            # same chat/sender to a new tab.
            rev = env_api.pool.effective(bot_id, {}).revision
            env_api.pool.release_binding(
                bot_id,
                expected_revision=rev,
                pairing_id=alice_binding.pairing_id,
                environ={},
            )
            rebound = env_api.pool.bind_p2p(
                bot_id,
                owner=LOCAL,
                tab_id=f"tab-alice-new-{index}",
                workspace_id=None,
                sender_open_id="ou_alice_rebind",
                chat_id="oc-alice-rebind",
                created_at=clock.value,
                environ={},
            )
            assert rebound.pairing_id != alice_binding.pairing_id

            release_turn.set()
            await asyncio.wait_for(task, timeout=2.0)
            assert env_api.wire.reply_texts() == []

            # Clean up the rebound Alice channel before the next iteration.
            rev = env_api.pool.effective(bot_id, {}).revision
            env_api.pool.release_binding(
                bot_id,
                expected_revision=rev,
                pairing_id=rebound.pairing_id,
                environ={},
            )

        # Now verify credential rotation fences an in-flight turn on Bob's channel.
        bob_admitted = asyncio.Event()
        release_bob = asyncio.Event()

        async def bob_dispatch(
            _tab_id: str,
            _text: str,
            _turn_id: str,
            *,
            admission_guard: Any,
            **_kwargs: Any,
        ) -> str:
            async with admission_guard():
                pass
            bob_admitted.set()
            await release_bob.wait()
            return "bob-reply-after-rotation"

        monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", bob_dispatch)
        old_effective = env_api.pool.effective(bot_id, {})
        bob_task = asyncio.create_task(
            bot_api._handle_sdk_event(
                bot_id,
                _sdk_dm(
                    "app-1",
                    "bob before rotation",
                    clock.value,
                    message_id="om-bob-rotate",
                    chat_id="oc-bob-stay",
                    sender_open_id="ou_bob_stay",
                ),
            )
        )
        await asyncio.wait_for(bob_admitted.wait(), timeout=2.0)
        env_api.pool.rotate_secrets(
            bot_id,
            app_secret="rotated-secret-value",
            expected_revision=old_effective.revision,
            environ={},
        )
        assert not env_api.pool.is_current_for_delivery(old_effective, {})
        release_bob.set()
        await asyncio.wait_for(bob_task, timeout=2.0)
        assert env_api.wire.reply_texts() == []

    asyncio.run(scenario())


def test_card_actions_and_dot_execution_resolve_non_first_channel_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta

    from claude_hub.api.routes.feishu_bot import card_actions
    from claude_hub.models.chat_message import ChatQuestion, utc_now
    from claude_hub.services.chat_message_inbox import ChatMessageInbox, InboxEvidence, InboxTarget
    from claude_hub.services.dot.execution import DotExecutionConflict, _check_switchable

    store = FeishuBotPoolStore(
        path=tmp_path / "pool.json",
        legacy_path=tmp_path / "legacy.json",
    )
    bot_id = store.create_bot(name="Multi", config=_config("app-multi"), environ={})
    store.update_bot(bot_id, expected_revision=0, mode=BOT_MODE_PER_CHANNEL, environ={})
    current = store.effective(bot_id, {})
    store.configure_callbacks(
        bot_id,
        callback_enabled=True,
        expected_revision=current.revision,
        verification_token="verify-token",
        encrypt_key="encrypt-key",
        expected_tenant_key="tenant-multi",
        environ={},
    )
    # Channel 1: Alice's DM (tab-alice).
    store.bind_p2p(
        bot_id,
        owner=LOCAL,
        tab_id="tab-alice",
        workspace_id=None,
        sender_open_id="ou-alice",
        chat_id="oc-alice-dm",
        created_at=100.0,
        environ={},
    )
    # Channel 2: Bob's DM (tab-bob) — non-first binding!
    bob_binding = store.bind_p2p(
        bot_id,
        owner=LOCAL,
        tab_id="tab-bob",
        workspace_id=None,
        sender_open_id="ou-bob",
        chat_id="oc-bob-dm",
        created_at=200.0,
        environ={},
    )
    # Channel 3: A group chat (tab-group) — non-first binding while entry.binding is p2p!
    entry = store.snapshot({}).get(bot_id)
    assert entry is not None
    store.bind_group(
        bot_id,
        owner=LOCAL,
        tab_id="tab-group",
        workspace_id=None,
        chat_id="oc-group-chat",
        chat_name="Team Group",
        expected_revision=entry.revision,
        environ={},
    )

    monkeypatch.setattr(bot_api, "_pool", store)
    monkeypatch.setattr(bot_api, "_validate_saved_target", lambda _b: None)

    # 1. Dot execution switch check blocks switching a non-first bound tab ("tab-bob").
    fake_dot_service: Any = SimpleNamespace(
        _peek_state=lambda: {"wake_schedule_id": None, "tidy_schedule_id": None}
    )
    with pytest.raises(DotExecutionConflict, match="Unbind the Feishu Bot"):
        _check_switchable(fake_dot_service, "tab-bob")

    # 2. Question mirror eligibility and mirroring target the question's own channel.
    async def run_mirror_checks() -> None:
        async def ordinary(*_args: Any) -> None:
            return None

        async def evidence(*_args: Any) -> InboxEvidence:
            return InboxEvidence("absent")

        inbox = ChatMessageInbox(
            tmp_path / "inbox.json", lambda _: InboxTarget("incarnation"), ordinary, evidence
        )
        now = utc_now()
        bob_question = ChatQuestion(
            question_ref="q-bob",
            tab_id="tab-bob",
            session_id="terminal-tab-tab-bob",
            incarnation="incarnation",
            turn_id="turn-bob",
            call_id="call-bob",
            run_epoch=1,
            question_id="0",
            prompt="Approve Bob?",
            options=["Yes", "No"],
            mode="native",
            created_at=now,
            expires_at=now + timedelta(hours=24),
        )
        group_question = bob_question.model_copy(
            update={
                "question_ref": "q-group",
                "tab_id": "tab-group",
                "session_id": "terminal-tab-tab-group",
            }
        )
        inbox.questions[bob_question.question_ref] = bob_question
        inbox.questions[group_question.question_ref] = group_question
        inbox._save()

        sent_cards: list[tuple[str, str, dict[str, Any]]] = []

        class FakeCardClient:
            def __init__(self, _config: Any) -> None:
                pass

            async def get_tenant_token(self) -> str:
                return "t-token"

            async def send_message_with_identity(
                self, chat_id: str, msg_type: str, content: dict[str, Any], **_kwargs: Any
            ) -> str:
                sent_cards.append((chat_id, msg_type, content))
                return "om-bob-card"

        monkeypatch.setattr(card_actions, "FeishuBotClient", FakeCardClient)
        monkeypatch.setattr(card_actions.answers, "inbox", lambda: inbox)
        monkeypatch.setattr(card_actions.answers, "live", lambda _q: (None, None, None))

        assert card_actions.question_mirror_eligible(bob_question) is True
        assert card_actions.question_mirror_eligible(group_question) is False
        assert await card_actions.mirror_question(group_question) is False
        assert await card_actions.mirror_question(bob_question) is True

        assert len(sent_cards) == 1
        assert sent_cards[0][0] == "oc-bob-dm"
        assert bob_question.mirror is not None
        assert bob_question.mirror.pairing_id == bob_binding.pairing_id
        assert bob_question.mirror.chat_id == "oc-bob-dm"
        assert bob_question.mirror.sender_open_id == "ou-bob"
        assert bob_question.mirror.state == "sent"
        _, resolved_binding = card_actions.current_binding(bob_question)
        assert resolved_binding.pairing_id == bob_binding.pairing_id

        # Sibling channel provisioning advances revision, but Bob's open card stays valid.
        store.bind_p2p(
            bot_id,
            owner=LOCAL,
            tab_id="tab-carol",
            workspace_id=None,
            sender_open_id="ou-carol",
            chat_id="oc-carol-dm",
            created_at=300.0,
            environ={},
        )
        _, resolved_after_sibling = card_actions.current_binding(bob_question)
        assert resolved_after_sibling.pairing_id == bob_binding.pairing_id

        # Unbinding and rebinding Bob's channel fences Bob's old card.
        from claude_hub.services.chat_message_inbox import InboxError

        rev = store.effective(bot_id, {}).revision
        store.release_binding(
            bot_id,
            expected_revision=rev,
            pairing_id=bob_binding.pairing_id,
            environ={},
        )
        store.bind_p2p(
            bot_id,
            owner=LOCAL,
            tab_id="tab-bob",
            workspace_id=None,
            sender_open_id="ou-bob",
            chat_id="oc-bob-dm",
            created_at=400.0,
            environ={},
        )
        with pytest.raises(InboxError, match="Question binding changed"):
            card_actions.current_binding(bob_question)

    asyncio.run(run_mirror_checks())


@pytest.mark.parametrize(
    "rotation_kind",
    [
        "app_secret",
        "verification_token",
        "encrypt_key",
        "expected_tenant_key",
        "callback_disabled",
        "rebind",
    ],
)
def test_card_delivery_and_patch_fenced_against_midflight_credential_or_binding_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rotation_kind: str
) -> None:
    """Rotating credentials/callbacks or rebinding the channel during
    get_tenant_token() (before bot._gate) must abort initial card send,
    question-card resolution patch_message_card, question reply send, and
    push_to_tab with zero outbound HTTP calls."""
    from datetime import timedelta

    from claude_hub.api.routes.feishu_bot import card_actions
    from claude_hub.models.chat_message import ChatQuestion, utc_now
    from claude_hub.services.chat_message_inbox import ChatMessageInbox, InboxEvidence, InboxTarget
    from claude_hub.services.feishu_bot import FeishuBotError

    store = FeishuBotPoolStore(
        path=tmp_path / "pool.json",
        legacy_path=tmp_path / "legacy.json",
    )
    bot_id = store.create_bot(name="CardFence", config=_config("app-cf"), environ={})
    store.update_bot(bot_id, expected_revision=0, mode=BOT_MODE_PER_CHANNEL, environ={})
    current = store.effective(bot_id, {})
    store.configure_callbacks(
        bot_id,
        callback_enabled=True,
        expected_revision=current.revision,
        verification_token="verify-initial",
        encrypt_key="encrypt-initial",
        expected_tenant_key="tenant-initial",
        environ={},
    )
    # Keep a sibling binding so per-row release does not advance generation.
    store.bind_p2p(
        bot_id,
        owner=LOCAL,
        tab_id="tab-sibling",
        workspace_id=None,
        sender_open_id="ou-sibling",
        chat_id="oc-sibling",
        created_at=100.0,
        environ={},
    )
    bob_binding = store.bind_p2p(
        bot_id,
        owner=LOCAL,
        tab_id="tab-bob",
        workspace_id=None,
        sender_open_id="ou-bob",
        chat_id="oc-bob",
        created_at=200.0,
        environ={},
    )
    monkeypatch.setattr(bot_api, "_pool", store)
    monkeypatch.setattr(bot_api, "_validate_saved_target", lambda _b: None)

    counter = 0

    def mutate_pool() -> None:
        nonlocal bob_binding, counter
        counter += 1
        eff = store.effective(bot_id, {})
        if rotation_kind == "app_secret":
            store.rotate_secrets(
                bot_id,
                app_secret=f"rotated-secret-{counter}",
                expected_revision=eff.revision,
                environ={},
            )
        elif rotation_kind == "verification_token":
            store.configure_callbacks(
                bot_id,
                callback_enabled=True,
                expected_revision=eff.revision,
                verification_token=f"verify-rotated-{counter}",
                environ={},
            )
        elif rotation_kind == "encrypt_key":
            store.configure_callbacks(
                bot_id,
                callback_enabled=True,
                expected_revision=eff.revision,
                encrypt_key=f"encrypt-rotated-{counter}",
                environ={},
            )
        elif rotation_kind == "expected_tenant_key":
            store.configure_callbacks(
                bot_id,
                callback_enabled=True,
                expected_revision=eff.revision,
                expected_tenant_key=f"tenant-rotated-{counter}",
                environ={},
            )
        elif rotation_kind == "callback_disabled":
            store.configure_callbacks(
                bot_id,
                callback_enabled=False,
                expected_revision=eff.revision,
                environ={},
            )
        else:
            store.release_binding(
                bot_id,
                expected_revision=eff.revision,
                pairing_id=bob_binding.pairing_id,
                environ={},
            )
            bob_binding = store.bind_p2p(
                bot_id,
                owner=LOCAL,
                tab_id="tab-bob",
                workspace_id=None,
                sender_open_id="ou-bob",
                chat_id="oc-bob",
                created_at=200.0 + counter,
                environ={},
            )

    def restore_callbacks_if_disabled() -> None:
        eff = store.effective(bot_id, {})
        if not eff.callback_enabled:
            store.configure_callbacks(
                bot_id,
                callback_enabled=True,
                expected_revision=eff.revision,
                verification_token=f"verify-restored-{counter}",
                encrypt_key=f"encrypt-restored-{counter}",
                expected_tenant_key=f"tenant-restored-{counter}",
                environ={},
            )

    async def scenario() -> None:
        async def ordinary(*_args: Any) -> None:
            return None

        async def evidence(*_args: Any) -> InboxEvidence:
            return InboxEvidence("absent")

        inbox = ChatMessageInbox(
            tmp_path / "inbox.json", lambda _: InboxTarget("incarnation"), ordinary, evidence
        )
        monkeypatch.setattr(card_actions.answers, "inbox", lambda: inbox)
        monkeypatch.setattr(card_actions.answers, "live", lambda _q: (None, None, None))

        http_calls: list[str] = []
        rotate_on_token = False

        class MutatingCardClient:
            def __init__(self, _config: Any) -> None:
                pass

            async def get_tenant_token(self) -> str:
                if rotate_on_token:
                    mutate_pool()
                return "t-token"

            async def send_message_with_identity(self, *_args: Any, **_kwargs: Any) -> str:
                http_calls.append("send_message_with_identity")
                return "om-sent-card"

            async def patch_message_card(self, *_args: Any, **_kwargs: Any) -> None:
                http_calls.append("patch_message_card")

        monkeypatch.setattr(card_actions, "FeishuBotClient", MutatingCardClient)

        now = utc_now()
        # 1. Initial card send (mirror.state == "queued"): rotate during get_tenant_token().
        q1 = ChatQuestion(
            question_ref="q-initial",
            tab_id="tab-bob",
            session_id="terminal-tab-tab-bob",
            incarnation="incarnation",
            turn_id="turn-1",
            call_id="call-1",
            run_epoch=1,
            question_id="0",
            prompt="Initial send?",
            options=["Yes", "No"],
            mode="native",
            created_at=now,
            expires_at=now + timedelta(hours=24),
        )
        inbox.questions[q1.question_ref] = q1
        inbox._save()
        rotate_on_token = True
        assert await card_actions.mirror_question(q1) is False
        assert http_calls == []
        assert q1.mirror is not None
        assert q1.mirror.state == "disabled"
        assert q1.mirror.action_digests == {}

        restore_callbacks_if_disabled()

        # 2. Card resolution patch (patch_message_card) & pending reply send:
        # First send a valid card with no mid-flight rotation.
        q2 = q1.model_copy(
            update={
                "question_ref": "q-patch",
                "mirror": None,
                "mirror_checked": False,
            }
        )
        inbox.questions[q2.question_ref] = q2
        inbox._save()
        rotate_on_token = False
        assert await card_actions.mirror_question(q2) is True
        assert http_calls == ["send_message_with_identity"]
        http_calls.clear()
        assert q2.mirror is not None and q2.mirror.state == "sent"

        # Now resolve q2 and rotate mid-flight during get_tenant_token() before patch_message_card.
        q2.state = "resolved"
        q2.mirror.retry_at = None
        rotate_on_token = True
        assert await card_actions.mirror_question(q2) is False
        assert http_calls == []
        assert q2.mirror.state == "disabled"
        assert q2.mirror.displayed_state == "open"

        restore_callbacks_if_disabled()

        # 3. Pending question reply send: send valid card, then rotate mid-flight on reply_state='pending'.
        q3 = q1.model_copy(
            update={
                "question_ref": "q-reply",
                "mirror": None,
                "mirror_checked": False,
            }
        )
        inbox.questions[q3.question_ref] = q3
        inbox._save()
        rotate_on_token = False
        assert await card_actions.mirror_question(q3) is True
        http_calls.clear()
        assert q3.mirror is not None and q3.mirror.state == "sent"

        q3.reply_state = "pending"
        q3.reply_text = "Thank you"
        q3.mirror.retry_at = None
        rotate_on_token = True
        assert await card_actions.mirror_question(q3) is False
        assert http_calls == []
        assert q3.mirror.state == "disabled"
        assert q3.reply_state == "pending"

        restore_callbacks_if_disabled()

        # 4. push_to_tab retry path: if card send fails with FeishuBotError and
        # credentials/binding rotate before the post fallback retry, the retry is blocked.
        if rotation_kind != "callback_disabled":
            push_attempts: list[str] = []

            class PushClient:
                def __init__(self, _config: Any) -> None:
                    pass

                async def get_tenant_token(self) -> str:
                    return "t-token"

                async def send_message(
                    self, _chat_id: str, msg_type: str, _content: dict[str, Any]
                ) -> None:
                    push_attempts.append(msg_type)
                    mutate_pool()
                    raise FeishuBotError("card refused by Feishu")

            monkeypatch.setattr(bot_api, "FeishuBotClient", PushClient)
            assert await bot_api.push_to_tab("tab-bob", "Body", title="Header") is False
            assert push_attempts == ["interactive"]

    asyncio.run(scenario())


def test_legacy_mirror_without_transport_digest_uses_strict_revision_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """U1: A legacy QuestionMirror deserialized without transport_digest/tab_id
    must require mirror.revision == current bot revision (not act as a wildcard).
    An untouched legacy mirror at the same revision stays usable and migrates
    its digest; a legacy mirror whose Bot was rotated pre-deploy is rejected
    with zero HTTP calls and without stamping the current digest."""
    from datetime import timedelta

    from claude_hub.api.routes.feishu_bot import card_actions
    from claude_hub.models.chat_message import ChatQuestion, QuestionMirror, utc_now
    from claude_hub.services.chat_message_inbox import ChatMessageInbox, InboxEvidence, InboxTarget

    store = FeishuBotPoolStore(
        path=tmp_path / "pool.json",
        legacy_path=tmp_path / "legacy.json",
    )
    bot_id = store.create_bot(name="LegacyCardBot", config=_config("app-leg"), environ={})
    eff = store.effective(bot_id, {})
    store.configure_callbacks(
        bot_id,
        callback_enabled=True,
        expected_revision=eff.revision,
        verification_token="verify-leg",
        encrypt_key="encrypt-leg",
        expected_tenant_key="tenant-leg",
        environ={},
    )
    bob_binding = store.bind_p2p(
        bot_id,
        owner=LOCAL,
        tab_id="tab-bob",
        workspace_id=None,
        sender_open_id="ou-bob",
        chat_id="oc-bob",
        created_at=100.0,
        environ={},
    )
    eff_at_mirror = store.effective(bot_id, {})
    assert eff_at_mirror.revision == 2

    monkeypatch.setattr(bot_api, "_pool", store)
    monkeypatch.setattr(bot_api, "_validate_saved_target", lambda _b: None)

    async def scenario() -> None:
        async def ordinary(*_args: Any) -> None:
            return None

        async def evidence(*_args: Any) -> InboxEvidence:
            return InboxEvidence("absent")

        inbox = ChatMessageInbox(
            tmp_path / "inbox.json", lambda _: InboxTarget("incarnation"), ordinary, evidence
        )
        monkeypatch.setattr(card_actions.answers, "inbox", lambda: inbox)
        monkeypatch.setattr(card_actions.answers, "live", lambda _q: (None, None, None))

        http_calls: list[str] = []

        class RecordingClient:
            def __init__(self, _config: Any) -> None:
                pass

            async def get_tenant_token(self) -> str:
                http_calls.append("get_tenant_token")
                return "t-token"

            async def patch_message_card(self, *_args: Any, **_kwargs: Any) -> None:
                http_calls.append("patch_message_card")

        monkeypatch.setattr(card_actions, "FeishuBotClient", RecordingClient)

        now = utc_now()
        # 1. Untouched legacy mirror (revision=2 == bot revision=2, no transport_digest/tab_id).
        q_untouched = ChatQuestion(
            question_ref="q-legacy-ok",
            tab_id="tab-bob",
            session_id="terminal-tab-tab-bob",
            incarnation="incarnation",
            turn_id="turn-1",
            call_id="call-1",
            run_epoch=1,
            question_id="0",
            prompt="Legacy untouched?",
            options=["Yes", "No"],
            mode="native",
            state="resolved",
            created_at=now,
            expires_at=now + timedelta(hours=24),
            mirror=QuestionMirror(
                bot_id=bot_id,
                app_id="app-leg",
                tenant_key="tenant-leg",
                pairing_id=bob_binding.pairing_id,
                generation=eff_at_mirror.generation,
                revision=eff_at_mirror.revision,
                chat_id="oc-bob",
                sender_open_id="ou-bob",
                send_uuid="uuid-leg-ok",
                message_id="om-leg-ok",
                state="sent",
                displayed_state="open",
            ),
        )
        assert q_untouched.mirror is not None
        assert q_untouched.mirror.transport_digest == ""
        assert q_untouched.mirror.tab_id == ""
        inbox.questions[q_untouched.question_ref] = q_untouched
        inbox._save()

        assert await card_actions.mirror_question(q_untouched) is True
        assert http_calls == ["get_tenant_token", "patch_message_card"]
        assert q_untouched.mirror.displayed_state == "resolved"
        assert q_untouched.mirror.transport_digest != ""
        assert q_untouched.mirror.tab_id == "tab-bob"
        http_calls.clear()

        # 2. Legacy mirror created at rev=2, then Bot secret rotated pre-deploy to rev=3.
        q_stale = ChatQuestion(
            question_ref="q-legacy-stale",
            tab_id="tab-bob",
            session_id="terminal-tab-tab-bob",
            incarnation="incarnation",
            turn_id="turn-2",
            call_id="call-2",
            run_epoch=1,
            question_id="0",
            prompt="Legacy rotated pre-deploy?",
            options=["Yes", "No"],
            mode="native",
            state="resolved",
            created_at=now,
            expires_at=now + timedelta(hours=24),
            mirror=QuestionMirror(
                bot_id=bot_id,
                app_id="app-leg",
                tenant_key="tenant-leg",
                pairing_id=bob_binding.pairing_id,
                generation=eff_at_mirror.generation,
                revision=eff_at_mirror.revision,
                chat_id="oc-bob",
                sender_open_id="ou-bob",
                send_uuid="uuid-leg-stale",
                message_id="om-leg-stale",
                state="sent",
                displayed_state="open",
            ),
        )
        inbox.questions[q_stale.question_ref] = q_stale
        inbox._save()

        store.rotate_secrets(
            bot_id,
            app_secret="rotated-pre-deploy-secret",
            expected_revision=eff_at_mirror.revision,
            environ={},
        )
        assert store.effective(bot_id, {}).revision == 3

        assert await card_actions.mirror_question(q_stale) is False
        assert http_calls == []
        assert q_stale.mirror is not None
        assert q_stale.mirror.state == "disabled"
        assert q_stale.mirror.displayed_state == "open"
        assert q_stale.mirror.transport_digest == ""

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "bad_transport_rev",
    ["oops", True, False, -1, 1.5, 6, [], {}],
)
def test_transport_revision_rejects_invalid_persisted_values(
    tmp_path: Path, bad_transport_rev: Any
) -> None:
    """U2: Invalid persisted transport_revision values must fail closed with
    FeishuBotPoolStateError rather than silently downgrading to 0."""
    from claude_hub.services.bot_pool.common import FeishuBotPoolStateError

    path = tmp_path / "secrets" / "feishu_bot_pool.json"
    write_document(
        path,
        {
            "version": _STATE_VERSION,
            "pool_revision": 1,
            "bots": {
                "bot-1": {
                    "bot_id": "bot-1",
                    "name": "One",
                    "app_id": "app-1",
                    "mode": BOT_MODE_SINGLE,
                    "credentials": {"app_secret": "secret-1"},
                    "revision": 5,
                    "generation": 1,
                    "transport_revision": bad_transport_rev,
                    "enabled": True,
                    "created_at": 1_700_000_000.0,
                    "updated_at": 1_700_000_000.0,
                    "pending": {},
                    "claims": {},
                    "bindings": [],
                    "revoked_at": None,
                }
            },
            "rate_limits": {},
        },
    )
    store = FeishuBotPoolStore(path=path, legacy_path=tmp_path / "secrets" / "feishu_bot.json")
    with pytest.raises(FeishuBotPoolStateError, match="bot.transport_revision"):
        store.snapshot({})
    with pytest.raises(FeishuBotPoolStateError, match="bot.transport_revision"):
        store.effective("bot-1", {})
    with pytest.raises(FeishuBotPoolStateError, match="bot.transport_revision"):
        store.transport_revision("bot-1", {})


def test_transport_revision_missing_baseline_and_authority_progression(tmp_path: Path) -> None:
    """U2: A legacy Bot entry without transport_revision defaults conservatively
    to its current revision, and subsequent mutations advance transport_revision
    only on credential/callback/generation/enable/mode changes."""
    path = tmp_path / "secrets" / "feishu_bot_pool.json"
    write_document(
        path,
        {
            "version": 3,
            "pool_revision": 1,
            "bots": {
                "bot-leg": {
                    "bot_id": "bot-leg",
                    "name": "Legacy",
                    "app_id": "app-leg",
                    "credentials": {"app_secret": "secret-leg"},
                    "revision": 5,
                    "generation": 1,
                    "enabled": True,
                    "created_at": 1_700_000_000.0,
                    "updated_at": 1_700_000_000.0,
                    "pending": {},
                    "claims": {},
                    "binding": None,
                    "revoked_at": None,
                }
            },
            "rate_limits": {},
        },
    )
    store = FeishuBotPoolStore(path=path, legacy_path=tmp_path / "secrets" / "feishu_bot.json")
    assert store.transport_revision("bot-leg", {}) == 5
    assert store.effective("bot-leg", {}).transport_revision == 5
    assert store.snapshot({}).get("bot-leg").transport_revision == 5  # type: ignore[union-attr]

    # Rename advances revision (5 -> 6), keeps transport_revision at 5, and persists both via write_document.
    store.update_bot("bot-leg", expected_revision=5, name="Renamed", environ={})
    eff = store.effective("bot-leg", {})
    assert (eff.revision, eff.transport_revision) == (6, 5)
    persisted = read_document(path)
    assert isinstance(persisted, dict)
    assert persisted["bots"]["bot-leg"]["revision"] == 6
    assert persisted["bots"]["bot-leg"]["transport_revision"] == 5

    # Mode switch advances both revision and transport_revision (6 -> 7).
    store.update_bot("bot-leg", expected_revision=6, mode=BOT_MODE_PER_CHANNEL, environ={})
    eff = store.effective("bot-leg", {})
    assert (eff.revision, eff.transport_revision) == (7, 7)

    # Channel binds, pairing claims, and per-row releases advance revision only.
    b1 = store.bind_p2p(
        "bot-leg",
        owner=LOCAL,
        tab_id="tab-1",
        workspace_id=None,
        sender_open_id="ou-1",
        chat_id="oc-1",
        environ={},
    )
    b2 = store.bind_p2p(
        "bot-leg",
        owner=LOCAL,
        tab_id="tab-2",
        workspace_id=None,
        sender_open_id="ou-2",
        chat_id="oc-2",
        environ={},
    )
    eff = store.effective("bot-leg", {})
    assert (eff.revision, eff.transport_revision) == (9, 7)

    store.release_binding("bot-leg", expected_revision=9, pairing_id=b1.pairing_id, environ={})
    eff = store.effective("bot-leg", {})
    assert (eff.revision, eff.transport_revision) == (10, 7)

    # Rotating secrets and configuring callbacks advance transport_revision.
    store.rotate_secrets("bot-leg", app_secret="sec-2", expected_revision=10, environ={})
    eff = store.effective("bot-leg", {})
    assert (eff.revision, eff.transport_revision) == (11, 11)

    store.configure_callbacks(
        "bot-leg",
        callback_enabled=True,
        expected_revision=11,
        verification_token="v-tok",
        encrypt_key="e-key",
        expected_tenant_key="t-key",
        environ={},
    )
    eff = store.effective("bot-leg", {})
    assert (eff.revision, eff.transport_revision) == (12, 12)

    # Releasing the last remaining binding advances generation and transport_revision.
    store.release_binding("bot-leg", expected_revision=12, pairing_id=b2.pairing_id, environ={})
    eff = store.effective("bot-leg", {})
    assert (eff.revision, eff.transport_revision) == (13, 13)


def test_secret_rotation_during_coalescing_window_splits_batches_and_delivers_new_event(
    env_api, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """U3: Holding an old-secret event inside the coalescing window, rotating the
    secret, and submitting a new-secret event for the same sender/chat must NOT
    coalesce the two credential epochs: the old event retires at admission while
    the new event is dispatched to the native bridge and answered."""

    async def scenario() -> None:
        monkeypatch.setattr(bot_api, "_MESSAGE_COALESCE_QUIET_SECONDS", 0.15)
        monkeypatch.setattr(bot_api, "_MESSAGE_COALESCE_MAX_WAIT_SECONDS", 0.30)

        bot_id = env_api.pool.create_bot(
            name="EpochBot",
            config=_config("app-epoch"),
            feishu_name="Epoch Bot",
            feishu_open_id="ou-current-bot",
            environ={},
        )
        env_api.pool.update_bot(bot_id, expected_revision=0, mode=BOT_MODE_PER_CHANNEL, environ={})
        env_api.pool.bind_p2p(
            bot_id,
            owner=LOCAL,
            tab_id="tab-alice",
            workspace_id=None,
            sender_open_id="ou_alice",
            chat_id="oc-alice",
            created_at=clock.value,
            environ={},
        )

        submitted: list[tuple[str, str]] = []

        async def fake_dispatch(
            tab_id: str,
            _text: str,
            _turn_id: str,
            *,
            admission_guard: Any,
            visible_text: str,
            **_kwargs: Any,
        ) -> str:
            async with admission_guard():
                submitted.append((tab_id, visible_text))
            return f"answered:{visible_text}"

        monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", fake_dispatch)

        old_event = _sdk_dm(
            "app-epoch",
            "old-epoch-msg",
            clock.value,
            message_id="om-old-epoch",
            chat_id="oc-alice",
            sender_open_id="ou_alice",
        )
        old_task = asyncio.create_task(bot_api._handle_sdk_event(bot_id, old_event))

        # Wait until old_event is waiting inside the coalescing window.
        while "tab-alice" not in bot_api._tab_dispatch_queues:
            await asyncio.sleep(0.005)
        queue = bot_api._tab_dispatch_queues["tab-alice"]
        assert queue.processor is not None

        # Rotate the secret while old_event is still in the coalescing window.
        rev = env_api.pool.effective(bot_id, {}).revision
        env_api.pool.rotate_secrets(
            bot_id,
            app_secret="new-epoch-secret",
            expected_revision=rev,
            environ={},
        )

        # Submit new_event under the new secret before old_event's quiet window expires.
        new_event = _sdk_dm(
            "app-epoch",
            "new-epoch-msg",
            clock.value,
            message_id="om-new-epoch",
            chat_id="oc-alice",
            sender_open_id="ou_alice",
        )
        new_task = asyncio.create_task(bot_api._handle_sdk_event(bot_id, new_event))

        results = await asyncio.gather(old_task, new_task, return_exceptions=True)
        assert results == [None, None]
        assert submitted == [("tab-alice", "new-epoch-msg")]
        assert env_api.wire.reply_texts() == ["answered:new-epoch-msg"]

    asyncio.run(scenario())


@pytest.mark.parametrize("roundtrip_kind", ["app_secret", "verification_token"])
def test_credential_or_callback_aba_roundtrip_fences_inflight_delivery_while_current_epoch_delivers(
    env_api, clock: Clock, monkeypatch: pytest.MonkeyPatch, roundtrip_kind: str
) -> None:
    """U4: An A->B->A rotation of app_secret or verification_token advances
    transport_revision even when the final value matches the initial value.
    An in-flight turn from the first A epoch must be rejected by
    is_current_for_delivery with zero outbound sends, while a new turn in the
    restored A epoch delivers its answer normally."""

    async def scenario() -> None:
        bot_id = env_api.pool.create_bot(
            name="AbaBot",
            config=_config("app-aba"),
            feishu_name="ABA Bot",
            feishu_open_id="ou-current-bot",
            environ={},
        )
        eff0 = env_api.pool.effective(bot_id, {})
        env_api.pool.configure_callbacks(
            bot_id,
            callback_enabled=True,
            expected_revision=eff0.revision,
            verification_token="v-token-A",
            encrypt_key="e-key-A",
            expected_tenant_key="tenant-A",
            environ={},
        )
        env_api.pool.bind_p2p(
            bot_id,
            owner=LOCAL,
            tab_id="tab-aba",
            workspace_id=None,
            sender_open_id="ou_alice",
            chat_id="oc-aba",
            created_at=clock.value,
            environ={},
        )
        old_effective = env_api.pool.effective(bot_id, {})
        assert env_api.pool.is_current_for_delivery(old_effective, {})

        admitted = asyncio.Event()
        release_old = asyncio.Event()

        async def gated_dispatch(
            _tab_id: str,
            _text: str,
            _turn_id: str,
            *,
            admission_guard: Any,
            visible_text: str,
            **_kwargs: Any,
        ) -> str:
            async with admission_guard():
                pass
            if visible_text == "old-epoch-question":
                admitted.set()
                await release_old.wait()
                return "old-epoch-answer"
            return "current-epoch-answer"

        monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", gated_dispatch)

        old_task = asyncio.create_task(
            bot_api._handle_sdk_event(
                bot_id,
                _sdk_dm(
                    "app-aba",
                    "old-epoch-question",
                    clock.value,
                    message_id="om-aba-old",
                    chat_id="oc-aba",
                    sender_open_id="ou_alice",
                ),
            )
        )
        await asyncio.wait_for(admitted.wait(), timeout=2.0)

        # Perform A -> B -> A rotation while old_task is in flight.
        if roundtrip_kind == "app_secret":
            rev1 = env_api.pool.effective(bot_id, {}).revision
            env_api.pool.rotate_secrets(
                bot_id,
                app_secret="secret-B",
                expected_revision=rev1,
                environ={},
            )
            rev2 = env_api.pool.effective(bot_id, {}).revision
            env_api.pool.rotate_secrets(
                bot_id,
                app_secret=_config("app-aba").app_secret,
                expected_revision=rev2,
                environ={},
            )
        else:
            rev1 = env_api.pool.effective(bot_id, {}).revision
            env_api.pool.configure_callbacks(
                bot_id,
                callback_enabled=True,
                expected_revision=rev1,
                verification_token="v-token-B",
                environ={},
            )
            rev2 = env_api.pool.effective(bot_id, {}).revision
            env_api.pool.configure_callbacks(
                bot_id,
                callback_enabled=True,
                expected_revision=rev2,
                verification_token="v-token-A",
                environ={},
            )

        restored_effective = env_api.pool.effective(bot_id, {})
        assert restored_effective.config == old_effective.config
        assert restored_effective.verification_token == old_effective.verification_token
        assert restored_effective.transport_revision > old_effective.transport_revision
        assert not env_api.pool.is_current_for_delivery(old_effective, {})
        assert env_api.pool.is_current_for_delivery(restored_effective, {})

        release_old.set()
        await asyncio.wait_for(old_task, timeout=2.0)
        # Old epoch answer must be suppressed with zero outbound replies.
        assert env_api.wire.reply_texts() == []

        # A turn in the current (restored A) epoch delivers normally.
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_dm(
                "app-aba",
                "current-epoch-question",
                clock.value,
                message_id="om-aba-current",
                chat_id="oc-aba",
                sender_open_id="ou_alice",
            ),
        )
        assert env_api.wire.reply_texts() == ["current-epoch-answer"]

    asyncio.run(scenario())


def test_bot_system_prompt_crud_validation_and_dispatch_injection(
    env_api, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bot-level shared system_prompt persists across PATCH updates (including when
    channels are active), advances CAS revision without advancing transport_revision,
    injects <feishu_bot_instructions> into provider_text while keeping visible_text
    clean, and round-trips through provider_text_for_stored_turn."""
    from claude_hub.services.agent_stream.turn_source import provider_text_for_stored_turn
    from claude_hub.services.bot_pool.common import _MAX_SYSTEM_PROMPT_CHARS

    bot_id = env_api.pool.create_bot(
        name="EvalsBot",
        config=_config("app-evals"),
        feishu_name="Evals Bot",
        feishu_open_id="ou-current-bot",
        environ={},
    )
    env_api.pool.update_bot(bot_id, expected_revision=0, mode=BOT_MODE_PER_CHANNEL, environ={})
    eff0 = env_api.pool.effective(bot_id, {})
    assert eff0.system_prompt is None

    # Set system_prompt via HTTP PATCH.
    sp_text = "你是 Evals 启动助手，默认使用 run-llmserver-trial 技能并在提交前确认参数。"
    res = env_api.client.patch(
        f"/api/feishu/bot/bots/{bot_id}",
        json={"system_prompt": f"  {sp_text}  ", "expected_revision": eff0.revision},
    )
    assert res.status_code == 200
    bot_summary = res.json()["bots"][0]
    assert bot_summary["system_prompt"] == sp_text
    eff1 = env_api.pool.effective(bot_id, {})
    assert eff1.system_prompt == sp_text
    assert eff1.revision == eff0.revision + 1
    assert eff1.transport_revision == eff0.transport_revision

    # Accept max-length ASCII (16,384 chars) and multi-byte UTF-8 Chinese (>=6,000 chars) via HTTP PATCH.
    max_ascii_sp = "A" * _MAX_SYSTEM_PROMPT_CHARS
    ascii_res = env_api.client.patch(
        f"/api/feishu/bot/bots/{bot_id}",
        json={"system_prompt": max_ascii_sp, "expected_revision": eff1.revision},
    )
    assert ascii_res.status_code == 200
    assert ascii_res.json()["bots"][0]["system_prompt"] == max_ascii_sp

    eff_ascii = env_api.pool.effective(bot_id, {})
    utf8_chinese_sp = "测" * 8000
    utf8_res = env_api.client.patch(
        f"/api/feishu/bot/bots/{bot_id}",
        json={"system_prompt": utf8_chinese_sp, "expected_revision": eff_ascii.revision},
    )
    assert utf8_res.status_code == 200
    assert utf8_res.json()["bots"][0]["system_prompt"] == utf8_chinese_sp

    # Accept 16,384 supplementary-plane emoji characters serialized with ensure_ascii=True (196 KiB).
    eff_emoji_prev = env_api.pool.effective(bot_id, {})
    emoji_sp = "😀" * _MAX_SYSTEM_PROMPT_CHARS
    escaped_body = json.dumps(
        {"system_prompt": emoji_sp, "expected_revision": eff_emoji_prev.revision},
        ensure_ascii=True,
    )
    assert len(escaped_body.encode("utf-8")) > 190_000
    emoji_res = env_api.client.patch(
        f"/api/feishu/bot/bots/{bot_id}",
        content=escaped_body,
        headers={"Content-Type": "application/json"},
    )
    assert emoji_res.status_code == 200
    assert emoji_res.json()["bots"][0]["system_prompt"] == emoji_sp

    # Restore sp_text for dispatch check below.
    eff_utf8 = env_api.pool.effective(bot_id, {})
    restore_res = env_api.client.patch(
        f"/api/feishu/bot/bots/{bot_id}",
        json={"system_prompt": sp_text, "expected_revision": eff_utf8.revision},
    )
    assert restore_res.status_code == 200
    eff1 = env_api.pool.effective(bot_id, {})

    # Reject invalid system_prompt types or over-long strings with 400.
    for bad_sp in (123, ["list"], {"dict": 1}, "x" * (_MAX_SYSTEM_PROMPT_CHARS + 1)):
        bad_res = env_api.client.patch(
            f"/api/feishu/bot/bots/{bot_id}",
            json={"system_prompt": bad_sp, "expected_revision": eff1.revision},
        )
        assert bad_res.status_code == 400

    captured: list[dict[str, Any]] = []

    async def fake_dispatch(
        tab_id: str,
        text: str,
        _turn_id: str,
        *,
        admission_guard: Any,
        visible_text: str,
        turn_metadata: dict[str, Any],
        **_kwargs: Any,
    ) -> str:
        async with admission_guard():
            captured.append(
                {
                    "tab_id": tab_id,
                    "text": text,
                    "visible": visible_text,
                    "metadata": turn_metadata,
                }
            )
        return f"evals-ack:{visible_text}"

    monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", fake_dispatch)

    async def scenario() -> None:
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_dm(
                "app-evals",
                "帮我跑一下 m13 基线评测",
                clock.value,
                message_id="om-evals-1",
                chat_id="oc-evals-dm",
                sender_open_id="ou_evals_user",
            ),
        )
        assert len(captured) == 1
        call = captured[0]
        assert call["visible"] == "帮我跑一下 m13 基线评测"
        assert sp_text not in call["visible"]
        assert f"<feishu_bot_instructions>\n{sp_text}\n</feishu_bot_instructions>" in call["text"]
        assert call["metadata"]["feishu"]["system_prompt"] == sp_text
        assert provider_text_for_stored_turn(call["visible"], call["metadata"]) == call["text"]

        # Updating/clearing system_prompt while an active channel is bound succeeds.
        rev_now = env_api.pool.effective(bot_id, {}).revision
        clear_res = env_api.client.patch(
            f"/api/feishu/bot/bots/{bot_id}",
            json={"system_prompt": "   ", "expected_revision": rev_now},
        )
        assert clear_res.status_code == 200
        assert clear_res.json()["bots"][0]["system_prompt"] is None
        assert env_api.pool.effective(bot_id, {}).system_prompt is None

    asyncio.run(scenario())


def test_per_channel_group_members_and_dms_get_isolated_tabs_with_shared_sp(
    env_api, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In per_channel mode:
    1. Binding a group creates the initial group tab (auto-tab-1).
    2. The first group member (Alice) speaking in that group claims auto-tab-1.
    3. A second group member (Bob) speaking in the same group auto-provisions a
       dedicated tab (auto-tab-2, named 'Feishu · Evals Group · ou…2222') so
       Alice and Bob have completely isolated contexts inside the same group.
    4. Alice can also DM the same Bot and get a separate private tab (auto-tab-3),
       proving group per-member channels and private DM channels coexist on one Bot.
    5. Releasing Bob's group channel by pairing_id leaves Alice's group channel
       and DM channel intact, and allows Bob to re-provision on his next mention."""

    env_api.wire.chats["oc-evals-grp"] = {
        "chat_id": "oc-evals-grp",
        "name": "Evals Group",
        "chat_mode": "topic",
        "chat_type": "public",
    }
    sp = "Shared Evals Bot System Prompt"
    bot_id = env_api.pool.create_bot(
        name="EvalsBot",
        config=_config("app-evals-grp"),
        feishu_name="Evals Bot",
        feishu_open_id="ou-current-bot",
        environ={},
    )
    env_api.pool.update_bot(
        bot_id,
        expected_revision=0,
        mode=BOT_MODE_PER_CHANNEL,
        system_prompt=sp,
        environ={},
    )

    # Bind the group in per_channel mode (creates auto-tab-1).
    entry = env_api.pool.snapshot({}).get(bot_id)
    assert entry is not None
    bind_res = env_api.client.post(
        f"/api/feishu/bot/bots/{bot_id}/bindings/group",
        json={"chat_id": "oc-evals-grp", "expected_revision": entry.revision},
    )
    assert bind_res.status_code == 200
    assert [t["id"] for t in env_api.tabs.created] == ["auto-tab-1"]
    assert env_api.tabs.created[0]["name"] == "Feishu · Evals Group"

    dispatched: list[tuple[str, str, str | None]] = []

    async def fake_dispatch(
        tab_id: str,
        _text: str,
        _turn_id: str,
        *,
        admission_guard: Any,
        visible_text: str,
        turn_metadata: dict[str, Any],
        **_kwargs: Any,
    ) -> str:
        async with admission_guard():
            dispatched.append((tab_id, visible_text, turn_metadata["feishu"].get("system_prompt")))
        return f"ack:{tab_id}:{visible_text}"

    monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", fake_dispatch)

    async def scenario() -> None:
        # 1. Alice speaks in the group -> claims auto-tab-1.
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_group_mention(
                "app-evals-grp",
                "alice eval task 1",
                clock.value,
                message_id="om-grp-alice-1",
                chat_id="oc-evals-grp",
                sender_open_id="ou_alice_1111",
            ),
        )
        assert [t["id"] for t in env_api.tabs.created] == ["auto-tab-1"]
        assert dispatched[-1] == ("auto-tab-1", "alice eval task 1", sp)
        snap = env_api.pool.snapshot({}).get(bot_id)
        assert snap is not None and len(snap.bindings) == 1
        assert snap.bindings[0].member_open_id == "ou_alice_1111"

        # 2. Bob speaks in the same group -> auto-provisions auto-tab-2 (no cooldown wait needed since auto-tab-1 was manual group bind).
        clock.advance(1.0)
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_group_mention(
                "app-evals-grp",
                "bob eval task 1",
                clock.value,
                message_id="om-grp-bob-1",
                chat_id="oc-evals-grp",
                sender_open_id="ou_bob_2222",
            ),
        )
        assert [t["id"] for t in env_api.tabs.created] == ["auto-tab-1", "auto-tab-2"]
        assert env_api.tabs.created[1]["name"] == "Feishu · Evals Group · ou…2222"
        assert dispatched[-1] == ("auto-tab-2", "bob eval task 1", sp)

        # 3. Follow-ups from Alice and Bob in the group stay on their respective tabs.
        clock.advance(1.0)
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_group_mention(
                "app-evals-grp",
                "alice eval followup",
                clock.value,
                message_id="om-grp-alice-2",
                chat_id="oc-evals-grp",
                sender_open_id="ou_alice_1111",
            ),
        )
        assert dispatched[-1] == ("auto-tab-1", "alice eval followup", sp)

        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_group_mention(
                "app-evals-grp",
                "bob eval followup",
                clock.value,
                message_id="om-grp-bob-2",
                chat_id="oc-evals-grp",
                sender_open_id="ou_bob_2222",
            ),
        )
        assert dispatched[-1] == ("auto-tab-2", "bob eval followup", sp)
        assert len(env_api.tabs.created) == 2

        # 4. Alice also DMs the same Bot -> after 5s cooldown, gets her own DM tab (auto-tab-3).
        clock.advance(6.0)
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_dm(
                "app-evals-grp",
                "alice private dm",
                clock.value,
                message_id="om-dm-alice-1",
                chat_id="oc-alice-private",
                sender_open_id="ou_alice_1111",
            ),
        )
        assert [t["id"] for t in env_api.tabs.created] == [
            "auto-tab-1",
            "auto-tab-2",
            "auto-tab-3",
        ]
        assert env_api.tabs.created[2]["name"] == "Feishu · DM ou…1111"
        assert dispatched[-1] == ("auto-tab-3", "alice private dm", sp)

        # 5. Release Bob's group channel by pairing_id; Alice's group channel remains active.
        snap = env_api.pool.snapshot({}).get(bot_id)
        assert snap is not None and len(snap.bindings) == 3
        bob_grp_binding = next(
            b for b in snap.bindings if b.is_group and b.member_open_id == "ou_bob_2222"
        )
        del_res = env_api.client.request(
            "DELETE",
            f"/api/feishu/bot/bots/{bot_id}/pairing",
            json={
                "expected_revision": snap.revision,
                "pairing_id": bob_grp_binding.pairing_id,
            },
        )
        assert del_res.status_code == 200
        assert len(del_res.json()["bots"][0]["bindings"]) == 2

        # Bob speaking again in the group after cooldown gets a fresh auto-tab-4.
        clock.advance(6.0)
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_group_mention(
                "app-evals-grp",
                "bob new session in group",
                clock.value,
                message_id="om-grp-bob-reopen",
                chat_id="oc-evals-grp",
                sender_open_id="ou_bob_2222",
            ),
        )
        assert [t["id"] for t in env_api.tabs.created] == [
            "auto-tab-1",
            "auto-tab-2",
            "auto-tab-3",
            "auto-tab-4",
        ]
        assert dispatched[-1] == ("auto-tab-4", "bob new session in group", sp)

    asyncio.run(scenario())


def test_per_channel_group_concurrent_first_speakers_and_pre_binding_or_unauthorized_guards(
    env_api, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression coverage for P1-2 and P1-3:
    1. A pre-binding message (timestamp < group bind created_at) must be rejected
       BEFORE claiming the initial unclaimed group tab or creating a member tab.
    2. Two group members speaking concurrently when the initial group binding is
       still unclaimed (member_open_id=None) must both succeed without a
       retry_context_changed drop (first speaker claims auto-tab-1, second speaker
       auto-provisions auto-tab-2).
    3. A pre-binding message from a third speaker after initial claim must not
       backdate or create a new tab.
    4. When the group binding owner is unauthorized, a group mention drops the
       unauthorized group bindings without creating or leaking any Chat tab."""

    env_api.wire.chats["oc-conc-grp"] = {
        "chat_id": "oc-conc-grp",
        "name": "Concurrent Group",
        "chat_mode": "topic",
        "chat_type": "public",
    }
    bot_id = env_api.pool.create_bot(
        name="ConcBot",
        config=_config("app-conc-grp"),
        feishu_name="Conc Bot",
        feishu_open_id="ou-current-bot",
        environ={},
    )
    env_api.pool.update_bot(
        bot_id,
        expected_revision=0,
        mode=BOT_MODE_PER_CHANNEL,
        environ={},
    )
    entry = env_api.pool.snapshot({}).get(bot_id)
    assert entry is not None
    bind_res = env_api.client.post(
        f"/api/feishu/bot/bots/{bot_id}/bindings/group",
        json={"chat_id": "oc-conc-grp", "expected_revision": entry.revision},
    )
    assert bind_res.status_code == 200
    assert [t["id"] for t in env_api.tabs.created] == ["auto-tab-1"]

    dispatched: list[tuple[str, str]] = []

    async def fake_dispatch(
        tab_id: str,
        _text: str,
        _turn_id: str,
        *,
        admission_guard: Any,
        visible_text: str,
        **_kwargs: Any,
    ) -> str:
        async with admission_guard():
            dispatched.append((tab_id, visible_text))
        return f"ack:{tab_id}:{visible_text}"

    monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", fake_dispatch)

    async def scenario() -> None:
        # 1. Pre-binding message (clock.value - 60s) on unclaimed group binding:
        # must NOT claim auto-tab-1 and must NOT dispatch.
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_group_mention(
                "app-conc-grp",
                "stale pre-bind msg",
                clock.value - 60.0,
                message_id="om-prebind-unclaimed",
                chat_id="oc-conc-grp",
                sender_open_id="ou_stale_user",
            ),
        )
        assert dispatched == []
        snap = env_api.pool.snapshot({}).get(bot_id)
        assert snap is not None and len(snap.bindings) == 1
        assert snap.bindings[0].member_open_id is None

        # 2. Concurrent first two speakers (Alice and Bob) while initial binding is unclaimed:
        # both enter _handle_sdk_event before _gate(bot_id) is acquired.
        clock.advance(1.0)
        await asyncio.gather(
            bot_api._handle_sdk_event(
                bot_id,
                _sdk_group_mention(
                    "app-conc-grp",
                    "alice concurrent 1",
                    clock.value,
                    message_id="om-conc-alice",
                    chat_id="oc-conc-grp",
                    sender_open_id="ou_alice_conc",
                ),
            ),
            bot_api._handle_sdk_event(
                bot_id,
                _sdk_group_mention(
                    "app-conc-grp",
                    "bob concurrent 1",
                    clock.value,
                    message_id="om-conc-bob",
                    chat_id="oc-conc-grp",
                    sender_open_id="ou_bob_conc",
                ),
            ),
        )
        assert [t["id"] for t in env_api.tabs.created] == ["auto-tab-1", "auto-tab-2"]
        assert sorted(dispatched) == sorted(
            [
                ("auto-tab-1", "alice concurrent 1"),
                ("auto-tab-2", "bob concurrent 1"),
            ]
        )

        # 3. Pre-binding message from a third speaker (Carol) after initial claim:
        # must NOT create auto-tab-3 and must NOT dispatch.
        clock.advance(6.0)
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_group_mention(
                "app-conc-grp",
                "carol pre-bind msg",
                clock.value - 120.0,
                message_id="om-prebind-carol",
                chat_id="oc-conc-grp",
                sender_open_id="ou_carol_conc",
            ),
        )
        assert [t["id"] for t in env_api.tabs.created] == ["auto-tab-1", "auto-tab-2"]
        assert len(dispatched) == 2

        # 4. Unauthorized owner: when _owner_is_authorized returns False, a mention
        # from Carol drops the unauthorized group bindings without creating a tab.
        monkeypatch.setattr(bot_api, "_owner_is_authorized", lambda _owner: False)
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_group_mention(
                "app-conc-grp",
                "carol after owner revoked",
                clock.value,
                message_id="om-unauth-carol",
                chat_id="oc-conc-grp",
                sender_open_id="ou_carol_conc",
            ),
        )
        assert [t["id"] for t in env_api.tabs.created] == ["auto-tab-1", "auto-tab-2"]
        snap_after = env_api.pool.snapshot({}).get(bot_id)
        assert snap_after is not None and snap_after.bindings == ()

    asyncio.run(scenario())


def test_per_channel_non_dyadic_millisecond_timestamps_and_workspace_auto_provisioning(
    env_api, clock: Clock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Regression coverage for Round 2 P1 (IEEE-754 float64 upward rounding on
    event.message_created_at_ms / 1000.0) and Bot-level Workspace provisioning:
    1. A non-dyadic millisecond timestamp like 1764500002002 (where 1764500002002 / 1000.0
       rounds up in float64) with now=1764500002.102 must NOT be rejected by
       feishu_message_time_status as message_before_binding when auto-provisioning
       either a per_channel group member tab or a per_channel DM tab.
    2. When a Bot has no workspace_id configured, auto-provisioning creates a
       dedicated Workspace ('Feishu · <bot.name>'), persists its id on the Bot,
       and sets new Chat tabs' cwd to that Workspace's path; when workspace_id
       is configured via PATCH, auto-provisioning uses that Workspace's path."""

    non_dyadic_ms = 1_764_500_002_002
    assert (non_dyadic_ms / 1000.0).as_integer_ratio()[0] * 1000 > (
        non_dyadic_ms / 1000.0
    ).as_integer_ratio()[1] * non_dyadic_ms
    floored = bot_api._floor_message_created_at_seconds(non_dyadic_ms)
    num, den = floored.as_integer_ratio()
    assert non_dyadic_ms * den >= num * 1000

    # Set up a fake workspace manager on auto_chat to verify workspace auto-creation & selection.
    ws_default_dir = str(tmp_path / "default_ws")
    ws_custom_dir = str(tmp_path / "custom_ws")
    (tmp_path / "default_ws").mkdir(parents=True, exist_ok=True)
    (tmp_path / "custom_ws").mkdir(parents=True, exist_ok=True)

    class FakeWorkspaceManager:
        def __init__(self) -> None:
            self.workspaces: dict[str, Any] = {
                "ws-custom": SimpleNamespace(
                    id="ws-custom", name="Custom Eval WS", path=ws_custom_dir
                )
            }
            self.created: list[Any] = []

        def get_workspace(self, ws_id: str) -> Any:
            return self.workspaces.get(ws_id)

        def list_workspaces(self) -> list[Any]:
            return list(self.workspaces.values())

        def create_workspace(self, payload: Any) -> Any:
            ws = SimpleNamespace(
                id=f"ws-auto-{len(self.created) + 1}",
                name=payload.name,
                path=ws_default_dir,
            )
            self.created.append(ws)
            self.workspaces[ws.id] = ws
            return ws

    fake_ws_mgr = FakeWorkspaceManager()
    env_api.auto_chat._workspace_manager = fake_ws_mgr
    env_api.auto_chat.default_cwd = ws_default_dir

    clock.value = 1_764_500_000.0
    env_api.wire.chats["oc-nd-grp"] = {
        "chat_id": "oc-nd-grp",
        "name": "ND Group",
        "chat_mode": "topic",
        "chat_type": "public",
    }
    bot_id = env_api.pool.create_bot(
        name="WorkspaceBot",
        config=_config("app-ws-bot"),
        feishu_name="WS Bot",
        feishu_open_id="ou-current-bot",
        environ={},
    )
    env_api.pool.update_bot(
        bot_id,
        expected_revision=0,
        mode=BOT_MODE_PER_CHANNEL,
        environ={},
    )

    # Binding the group with workspace_id=None auto-creates 'Feishu · WorkspaceBot'
    # and sets auto-tab-1's cwd to ws_default_dir, while persisting workspace_id on the Bot.
    entry = env_api.pool.snapshot({}).get(bot_id)
    assert entry is not None and entry.workspace_id is None
    bind_res = env_api.client.post(
        f"/api/feishu/bot/bots/{bot_id}/bindings/group",
        json={"chat_id": "oc-nd-grp", "expected_revision": entry.revision},
    )
    assert bind_res.status_code == 200
    assert len(fake_ws_mgr.created) == 1
    assert fake_ws_mgr.created[0].name == "Feishu · WorkspaceBot"
    assert env_api.tabs.created[0]["cwd"] == ws_default_dir
    assert bind_res.json()["bots"][0]["workspace_id"] == "ws-auto-1"

    dispatched: list[tuple[str, str]] = []

    async def fake_dispatch(
        tab_id: str,
        _text: str,
        _turn_id: str,
        *,
        admission_guard: Any,
        visible_text: str,
        **_kwargs: Any,
    ) -> str:
        async with admission_guard():
            dispatched.append((tab_id, visible_text))
        return f"ack:{tab_id}:{visible_text}"

    monkeypatch.setattr(bot_api, "dispatch_tab_chat_and_wait", fake_dispatch)

    async def scenario() -> None:
        # 1. First member Alice claims auto-tab-1 at t=1764500001.0.
        clock.value = 1_764_500_001.0
        await bot_api._handle_sdk_event(
            bot_id,
            _sdk_group_mention(
                "app-ws-bot",
                "alice msg",
                clock.value,
                message_id="om-nd-alice",
                chat_id="oc-nd-grp",
                sender_open_id="ou_nd_alice",
            ),
        )
        assert dispatched == [("auto-tab-1", "alice msg")]

        # 2. Switch Bot workspace_id to 'ws-custom' via PATCH (while anchor binding has workspace_id='ws-auto-1').
        # Also verify that an unknown workspace_id is rejected with 400.
        eff_now = env_api.pool.effective(bot_id, {})
        bad_ws_res = env_api.client.patch(
            f"/api/feishu/bot/bots/{bot_id}",
            json={"workspace_id": "ws-does-not-exist", "expected_revision": eff_now.revision},
        )
        assert bad_ws_res.status_code == 400

        # Simulate a non-null anchor.workspace_id ('ws-auto-1') on the claimed initial group binding
        # to verify that the Bot's configured workspace_id ('ws-custom') takes precedence over anchor.workspace_id.
        raw_state = read_document(env_api.pool.path)
        raw_state["bots"][bot_id]["bindings"][0]["workspace_id"] = "ws-auto-1"
        write_document(env_api.pool.path, raw_state)

        patch_res = env_api.client.patch(
            f"/api/feishu/bot/bots/{bot_id}",
            json={"workspace_id": "ws-custom", "expected_revision": eff_now.revision},
        )
        assert patch_res.status_code == 200
        assert patch_res.json()["bots"][0]["workspace_id"] == "ws-custom"

        # 3. Second member Bob sends a message with non-dyadic create_time='1764500002002'
        # arriving at now=1764500002.102 -> must NOT be rejected as message_before_binding,
        # and auto-tab-2 uses ws_custom_dir!
        clock.value = 1_764_500_002.102
        bob_event = _sdk_group_mention(
            "app-ws-bot",
            "bob non-dyadic msg",
            clock.value,
            message_id="om-nd-bob",
            chat_id="oc-nd-grp",
            sender_open_id="ou_nd_bob",
        )
        bob_event.event.message.create_time = str(non_dyadic_ms)
        await bot_api._handle_sdk_event(bot_id, bob_event)
        assert [t["id"] for t in env_api.tabs.created] == ["auto-tab-1", "auto-tab-2"]
        assert env_api.tabs.created[1]["cwd"] == ws_custom_dir
        assert dispatched[-1] == ("auto-tab-2", "bob non-dyadic msg")

        # 4. Private DM sender Carol with non-dyadic create_time='1764500008002'
        # arriving at now=1764500008.102 -> also succeeds and uses ws_custom_dir!
        clock.value = 1_764_500_008.102
        dm_event = _sdk_dm(
            "app-ws-bot",
            "carol non-dyadic dm",
            clock.value,
            message_id="om-nd-carol",
            chat_id="oc-nd-carol",
            sender_open_id="ou_nd_carol",
        )
        dm_event.event.message.create_time = "1764500008002"
        await bot_api._handle_sdk_event(bot_id, dm_event)
        assert [t["id"] for t in env_api.tabs.created] == [
            "auto-tab-1",
            "auto-tab-2",
            "auto-tab-3",
        ]
        assert env_api.tabs.created[2]["cwd"] == ws_custom_dir
        assert dispatched[-1] == ("auto-tab-3", "carol non-dyadic dm")

    asyncio.run(scenario())
