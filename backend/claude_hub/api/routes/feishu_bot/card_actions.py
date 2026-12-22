"""Authenticated card callbacks and durable question mirror projection.

Only this POST surface is cookie-free. Possession of a card value alone never
identifies an authorized operator. No callback value is executed as a command.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import time
import uuid
from collections import deque
from datetime import timedelta
from typing import Any, cast

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad
from fastapi import APIRouter, HTTPException, Request

from ....models import User
from ....models.chat_message import (
    ChatQuestion,
    QuestionAnswerCreate,
    QuestionCardIdentity,
    QuestionMirror,
    utc_now,
)
from ....services.agent_stream.question_answers import answers
from ....services.chat_message_inbox import InboxError
from ....services.feishu_bot import FeishuBotClient, FeishuMessageEvent
from ....services.feishu_bot_pool import FeishuBotPoolError
from ....services.feishu_message_format import build_feishu_question_card_payload
from ....services.sleep_evolution import (
    SLEEP_EVOLUTION_ACTION_KIND,
    SLEEP_EVOLUTION_DECISIONS,
    SleepEvolutionDecision,
    is_valid_sleep_evolution_id,
    sleep_evolution_coordinator,
)

_rates: dict[str, deque[float]] = {}
_mirror_locks: dict[str, asyncio.Lock] = {}


def _entry_bindings(entry: Any) -> tuple[Any, ...]:
    if not entry:
        return ()
    bindings = getattr(entry, "bindings", None)
    if bindings:
        return tuple(bindings)
    single = getattr(entry, "binding", None)
    return (single,) if single is not None else ()


def _tab_binding(entry: Any, tab_id: str) -> Any:
    return next((item for item in _entry_bindings(entry) if item.tab_id == tab_id), None)


def _transport_digest(effective: Any) -> str:
    config = getattr(effective, "config", None)
    payload = {
        "app_id": getattr(effective, "app_id", ""),
        "api_base_url": getattr(config, "api_base_url", "") if config else "",
        "app_secret": getattr(config, "app_secret", "") if config else "",
        "callback_enabled": bool(getattr(effective, "callback_enabled", False)),
        "verification_token": getattr(effective, "verification_token", None) or "",
        "encrypt_key": getattr(effective, "encrypt_key", None) or "",
        "expected_tenant_key": getattr(effective, "expected_tenant_key", None) or "",
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def current_binding(q: ChatQuestion, *, expected_effective: Any | None = None) -> tuple[Any, Any]:
    from ... import feishu_bot as bot

    mirror = q.mirror
    if mirror is None:
        raise InboxError(409, "Question has no Feishu mirror")
    try:
        if expected_effective is not None:
            is_delivery_current = getattr(bot._pool, "is_current_for_delivery", None)
            if callable(is_delivery_current) and not is_delivery_current(expected_effective):
                raise InboxError(409, "Question binding changed")
        effective = bot._pool.effective(mirror.bot_id)
        entry = bot._pool.snapshot().get(mirror.bot_id)
        binding = next(
            (
                item
                for item in _entry_bindings(entry)
                if item.pairing_id == mirror.pairing_id or item.tab_id == q.tab_id
            ),
            None,
        )
        transport_rev_fn = getattr(bot._pool, "transport_revision", None)
        transport_rev = (
            transport_rev_fn(mirror.bot_id)
            if callable(transport_rev_fn)
            else getattr(effective, "transport_revision", effective.revision)
        )
        if mirror.transport_digest:
            transport_valid = (
                transport_rev <= mirror.revision
                and _transport_digest(effective) == mirror.transport_digest
            )
        else:
            # Legacy mirrors created before transport_digest existed fall back
            # to strict revision equality instead of acting as a wildcard.
            transport_valid = effective.revision == mirror.revision
        expected_tab_id = mirror.tab_id or q.tab_id
        if (
            not effective.callback_enabled
            or not binding
            or binding.is_group
            or not bot._owner_is_authorized(binding.owner)
            or not bot._binding_still_routes(effective, binding)
            or not transport_valid
            or (
                effective.app_id,
                effective.generation,
                effective.expected_tenant_key,
                binding.pairing_id,
                binding.chat_id,
                binding.sender_open_id,
                binding.tab_id,
            )
            != (
                mirror.app_id,
                mirror.generation,
                mirror.tenant_key,
                mirror.pairing_id,
                mirror.chat_id,
                mirror.sender_open_id,
                expected_tab_id,
            )
        ):
            raise InboxError(409, "Question binding changed")
        return effective, binding
    except FeishuBotPoolError as exc:
        raise InboxError(409, "Question binding unavailable") from exc


def question_mirror_eligible(q: ChatQuestion) -> bool:
    """Delivery failure cannot revoke a supported waiting question's ownership."""
    from ... import feishu_bot as bot

    entry = bot._bot_bound_to_tab(q.tab_id)
    binding = _tab_binding(entry, q.tab_id)
    # answering a card is a private-chat capability; a group-bound Bot must
    # keep the question inside the Chat instead of posting a card nobody there
    # is allowed to answer.
    if not entry or not binding or binding.is_group:
        return False
    effective = bot._pool.effective(entry.bot_id)
    return bool(
        effective.callback_enabled
        and effective.expected_tenant_key
        and bot._owner_is_authorized(binding.owner)
        and bot._binding_still_routes(effective, binding)
    )


async def mirror_question(q: ChatQuestion, *, remirror: bool = False) -> bool:
    async with _mirror_locks.setdefault(q.question_ref, asyncio.Lock()):
        return await _mirror_question(q, remirror=remirror)


async def _mirror_question(q: ChatQuestion, *, remirror: bool = False) -> bool:
    from ... import feishu_bot as bot

    inbox = answers.inbox()
    if q.mirror is None or remirror:
        if not remirror and q.mirror_checked:
            return False
        q.mirror_checked = True
        inbox._save()
        if q.state != "open":
            return False
        answers.live(q)
        entry = bot._bot_bound_to_tab(q.tab_id)
        binding = _tab_binding(entry, q.tab_id)
        if not entry or not binding or binding.is_group:
            return False
        effective = bot._pool.effective(entry.bot_id)
        if not effective.callback_enabled or not effective.expected_tenant_key:
            return False
        if not bot._owner_is_authorized(binding.owner):
            return False
        if q.mirror and q.mirror.message_id:
            identity = QuestionCardIdentity(
                bot_id=q.mirror.bot_id,
                app_id=q.mirror.app_id,
                chat_id=q.mirror.chat_id,
                message_id=q.mirror.message_id,
            )
            if identity not in q.retired_cards:
                q.retired_cards.append(identity)
        q.mirror = QuestionMirror(
            bot_id=entry.bot_id,
            app_id=effective.app_id,
            tenant_key=effective.expected_tenant_key,
            pairing_id=binding.pairing_id,
            generation=effective.generation,
            revision=effective.revision,
            chat_id=binding.chat_id,
            sender_open_id=binding.sender_open_id,
            tab_id=binding.tab_id,
            transport_digest=_transport_digest(effective),
            send_uuid=str(uuid.uuid4()),
        )
        if remirror:
            q.expires_at = utc_now() + timedelta(hours=24)
        inbox._save()
    mirror = q.mirror
    try:
        effective, resolved_binding = current_binding(q)
    except InboxError:
        mirror.state = "disabled"
        mirror.action_digests.clear()
        inbox._save()
        return False
    if not mirror.transport_digest or not mirror.tab_id:
        mirror.transport_digest = mirror.transport_digest or _transport_digest(effective)
        mirror.tab_id = mirror.tab_id or resolved_binding.tab_id
        inbox._save()
    remote_state = "expired" if q.state == "open" and q.expires_at <= utc_now() else q.state
    if mirror.retry_at is not None and mirror.retry_at > utc_now():
        return mirror.state == "sent"
    if mirror.state in {"queued", "sent"} and (
        mirror.state == "queued"
        or mirror.displayed_state != remote_state
        or q.reply_state in {"pending", "sending"}
    ):
        mirror.retry_at = utc_now() + timedelta(
            seconds=min(3600, 3 * 2 ** min(mirror.attempts, 10))
        )
        mirror.attempts += 1
        inbox._save()
    if mirror.state == "queued":
        if remote_state != "open":
            mirror.state = "disabled"
            inbox._save()
            return False
        values = [(label, secrets.token_urlsafe(32)) for label in q.options]
        other = secrets.token_urlsafe(32)
        mirror.action_digests = {
            hashlib.sha256(token.encode()).hexdigest(): {
                "operation": "question_answer",
                "selected": label,
            }
            for label, token in values
        }
        mirror.action_digests[hashlib.sha256(other.encode()).hexdigest()] = {
            "operation": "question_text_hint"
        }
        card = build_feishu_question_card_payload(
            q.prompt, values, question_ref=q.question_ref, other_token=other
        )
        client = FeishuBotClient(effective.config)
        # Token acquisition outside gate; recheck exact binding before side effect.
        await client.get_tenant_token()
        async with bot._gate(effective.bot_id):
            try:
                current_binding(q, expected_effective=effective)
                answers.live(q)
            except InboxError:
                mirror.state = "disabled"
                mirror.action_digests.clear()
                inbox._save()
                return False
            if q.state != "open":
                return False
            mirror.state = "sending"
            inbox._save()
            try:
                async with asyncio.timeout(15):
                    message_id = await client.send_message_with_identity(
                        mirror.chat_id, card.msg_type, card.content, uuid=mirror.send_uuid
                    )
            except Exception:
                mirror.state = "uncertain"
                inbox._save()
                return False
            mirror.message_id, mirror.state = message_id, "sent"
            mirror.displayed_state = "open"
            mirror.retry_at, mirror.attempts = None, 0
            inbox._save()
    elif mirror.state == "sending":
        # Persisted send fence after restart is ambiguous; no blind duplicate.
        mirror.state = "uncertain"
        inbox._save()
    if mirror.state == "sent" and mirror.displayed_state != remote_state:
        item = inbox.messages.get(q.answer_id or "")
        answer = None
        if item and item.message:
            answer = json.loads(item.message)["answers"][0]["selected"][0]
        card = build_feishu_question_card_payload(
            q.prompt,
            [],
            question_ref=q.question_ref,
            other_token="",
            state=remote_state,
            answer=answer,
        )
        client = FeishuBotClient(effective.config)
        await client.get_tenant_token()
        async with bot._gate(effective.bot_id):
            try:
                current_binding(q, expected_effective=effective)
            except InboxError:
                mirror.state = "disabled"
                mirror.action_digests.clear()
                inbox._save()
                return False
            async with asyncio.timeout(15):
                await client.patch_message_card(str(mirror.message_id), card.content)
            mirror.displayed_state = remote_state
            mirror.retry_at, mirror.attempts = None, 0
            inbox._save()
    if q.reply_state == "sending":
        q.reply_state = "uncertain"
        inbox._save()
    elif q.reply_state == "pending" and mirror.state == "sent":
        client = FeishuBotClient(effective.config)
        await client.get_tenant_token()
        async with bot._gate(effective.bot_id):
            try:
                current_binding(q, expected_effective=effective)
            except InboxError:
                mirror.state = "disabled"
                mirror.action_digests.clear()
                inbox._save()
                return False
            q.reply_state = "sending"
            inbox._save()
            try:
                async with asyncio.timeout(15):
                    await client.send_message_with_identity(
                        mirror.chat_id,
                        "text",
                        {"text": q.reply_text[:20000]},
                        uuid=str(
                            uuid.uuid5(uuid.NAMESPACE_URL, f"question-reply:{q.question_ref}")
                        ),
                    )
            except Exception:
                q.reply_state = "uncertain"
            else:
                q.reply_state, q.reply_text = "sent", ""
            inbox._save()
    return mirror.state == "sent"


def _decode(raw: bytes, headers: Any, effective: Any) -> dict[str, Any]:
    import base64

    key, token = effective.encrypt_key, effective.verification_token
    if not effective.callback_enabled or not key or not token:
        raise HTTPException(403, "Card callbacks disabled")
    try:
        signature = headers.get("x-lark-signature")
        if signature:
            stamp, nonce = headers.get("x-lark-request-timestamp", ""), headers.get(
                "x-lark-request-nonce", ""
            )
            if (
                not stamp.isdecimal()
                or len(stamp) > 16
                or not 1 <= len(nonce) <= 256
                or abs(time.time() - int(stamp)) > 300
            ):
                raise ValueError
            expected = hashlib.sha256((stamp + nonce + key).encode() + raw).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError
        envelope = json.loads(raw)
        encrypted = base64.b64decode(envelope["encrypt"], validate=True)
        if len(encrypted) < 32 or len(encrypted) % 16:
            raise ValueError
        cipher = AES.new(hashlib.sha256(key.encode()).digest(), AES.MODE_CBC, encrypted[:16])
        payload = json.loads(unpad(cipher.decrypt(encrypted[16:]), 16))
        if not isinstance(payload, dict):
            raise ValueError
        challenge = payload.get("type") == "url_verification"
        if not challenge and not signature:
            raise ValueError
        actual = payload.get("token") if challenge else payload.get("header", {}).get("token")
        if not isinstance(actual, str) or not hmac.compare_digest(actual, token):
            raise ValueError
        return payload
    except (ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(403, "Invalid card callback authentication") from None


def _toast(text: str, kind: str = "info") -> dict[str, Any]:
    return {"toast": {"type": kind, "content": text}}


def _verify_sleep_evolution_operator(
    bot_id: str,
    header: dict[str, Any],
    event: dict[str, Any],
    context: dict[str, Any],
    operator: dict[str, Any],
) -> tuple[str, str]:
    """Authenticate bot callback identity and authorized private operator binding."""
    from ... import feishu_bot as bot

    try:
        effective = bot._pool.effective(bot_id)
    except FeishuBotPoolError:
        raise HTTPException(403, "Bot unavailable") from None
    entry = bot._pool.snapshot().get(bot_id)
    if (
        not effective.callback_enabled
        or not effective.expected_tenant_key
        or header.get("app_id") != effective.app_id
        or header.get("tenant_key") != effective.expected_tenant_key
        or operator.get("tenant_key") != effective.expected_tenant_key
        or event.get("host") != "im_message"
    ):
        raise HTTPException(403, "Card binding mismatch")

    stamp = header.get("create_time")
    if not isinstance(stamp, str) or not stamp.isdecimal():
        raise HTTPException(403, "Invalid card event time")
    divisor = 1_000_000 if len(stamp) >= 16 else (1_000 if len(stamp) >= 13 else 1)
    if abs(time.time() - int(stamp) / divisor) > 300:
        raise HTTPException(403, "Invalid card event time")

    chat_id = context.get("open_chat_id")
    message_id = context.get("open_message_id")
    open_id = operator.get("open_id")
    if not isinstance(chat_id, str) or not chat_id or not isinstance(open_id, str) or not open_id:
        raise HTTPException(403, "Card operator identity missing")

    matched_binding = next(
        (
            binding
            for binding in _entry_bindings(entry)
            if not binding.is_group
            and binding.chat_id == chat_id
            and binding.sender_open_id == open_id
            and bot._owner_is_authorized(binding.owner)
            and bot._binding_still_routes(effective, binding)
        ),
        None,
    )
    if matched_binding is None:
        raise HTTPException(403, "Operator is not authorized for this bot binding")
    return chat_id, str(message_id or "")


async def _handle_sleep_evolution_action(
    *,
    bot_id: str,
    header: dict[str, Any],
    event: dict[str, Any],
    context: dict[str, Any],
    operator: dict[str, Any],
    value: dict[str, Any],
    event_key: str,
    fingerprint: str,
    inbox: Any,
) -> dict[str, Any]:
    digest_id = value.get("digest_id")
    item_id = value.get("item_id")
    decision = value.get("decision")
    if (
        not is_valid_sleep_evolution_id(digest_id)
        or not is_valid_sleep_evolution_id(item_id)
        or not isinstance(decision, str)
        or decision not in SLEEP_EVOLUTION_DECISIONS
    ):
        raise HTTPException(400, "Invalid sleep_evolution card payload")

    chat_id, message_id = _verify_sleep_evolution_operator(bot_id, header, event, context, operator)

    submission = sleep_evolution_coordinator.submit(
        bot_id=bot_id,
        chat_id=chat_id,
        message_id=message_id,
        digest_id=str(digest_id),
        item_id=str(item_id),
        decision=cast(SleepEvolutionDecision, decision),
    )
    async with inbox._lock:
        inbox.callback_receipts[event_key] = {
            "fingerprint": fingerprint,
            "kind": SLEEP_EVOLUTION_ACTION_KIND,
            "decision": decision,
        }
        inbox._save()
    return _toast(submission.toast_text, submission.toast_type)


async def handle_action(bot_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    header, event = payload.get("header"), payload.get("event")
    if not isinstance(header, dict) or not isinstance(event, dict):
        raise HTTPException(400, "Invalid callback schema")
    if payload.get("schema") != "2.0" or header.get("event_type") != "card.action.trigger":
        raise HTTPException(400, "Unsupported callback type")
    event_id = header.get("event_id")
    if not isinstance(event_id, str) or not 1 <= len(event_id) <= 256:
        raise HTTPException(400, "Invalid callback identity")
    inbox = answers.inbox()
    fingerprint = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    event_key = f"{bot_id}:{event_id}"
    prior = inbox.callback_receipts.get(event_key)
    if prior:
        if prior["fingerprint"] != fingerprint:
            raise HTTPException(409, "Callback event payload changed")
        if prior.get("kind") == SLEEP_EVOLUTION_ACTION_KIND:
            return _toast("操作已受理，无需重复点击")
        return _toast("Answer already received")
    context, operator, action = event.get("context"), event.get("operator"), event.get("action")
    if (
        not isinstance(context, dict)
        or not isinstance(operator, dict)
        or not isinstance(action, dict)
    ):
        raise HTTPException(400, "Invalid card context")
    value = action.get("value")
    if isinstance(value, dict) and value.get("kind") == SLEEP_EVOLUTION_ACTION_KIND:
        return await _handle_sleep_evolution_action(
            bot_id=bot_id,
            header=header,
            event=event,
            context=context,
            operator=operator,
            value=value,
            event_key=event_key,
            fingerprint=fingerprint,
            inbox=inbox,
        )
    if (
        not isinstance(value, dict)
        or type(value.get("v")) is not int
        or value.get("v") != 1
        or value.get("hub_action") not in {"question_answer", "question_text_hint"}
    ):
        raise HTTPException(400, "Unsupported card operation")
    token = value.get("hub_token")
    if not isinstance(token, str) or not 16 <= len(token) <= 128:
        raise HTTPException(403, "Invalid card action")
    digest = hashlib.sha256(token.encode()).hexdigest()
    q = next(
        (
            q
            for q in inbox.questions.values()
            if q.mirror and q.mirror.bot_id == bot_id and digest in q.mirror.action_digests
        ),
        None,
    )
    if not q or not q.mirror:
        raise HTTPException(403, "Unknown card action")
    try:
        _, binding = current_binding(q)
        m = q.mirror
        if (
            header.get("app_id"),
            header.get("tenant_key"),
            operator.get("tenant_key"),
            operator.get("open_id"),
            context.get("open_chat_id"),
            context.get("open_message_id"),
            event.get("host"),
        ) != (
            m.app_id,
            m.tenant_key,
            m.tenant_key,
            m.sender_open_id,
            m.chat_id,
            m.message_id,
            "im_message",
        ) or not m.message_id:
            raise HTTPException(403, "Card binding mismatch")
        stamp = header.get("create_time")
        if (
            not isinstance(stamp, str)
            or not stamp.isdecimal()
            or abs(time.time() - int(stamp) / 1_000_000) > 300
        ):
            raise HTTPException(403, "Invalid card event time")
        if q.expires_at <= utc_now() or q.state != "open":
            return _toast("This question is expired or already answered", "warning")
        action_record = m.action_digests[digest]
        if action_record["operation"] != value["hub_action"]:
            raise HTTPException(400, "Invalid card operation")
        if action_record["operation"] == "question_text_hint":
            if value["hub_action"] != "question_text_hint":
                raise HTTPException(400, "Invalid card operation")
            return _toast(f"Reply to this card, or send /answer {q.question_ref} your text")
        if value["hub_action"] != "question_answer":
            raise HTTPException(400, "Invalid card operation")
        user = User(open_id=binding.owner.open_id, name="Feishu", email=binding.owner.email)
        await answers.admit(
            q,
            user,
            QuestionAnswerCreate(
                call_id=f"card:{bot_id}:{hashlib.sha256(event_id.encode()).hexdigest()}",
                selected=[action_record["selected"]],
            ),
            callback=(event_key, fingerprint),
            source="feishu",
            mirror_send_uuid=m.send_uuid,
            action_digest=digest,
        )
        return _toast("Answer received; delivering to Hub")
    except InboxError as exc:
        if exc.status == 409:
            return _toast("This question is stale or already answered", "warning")
        raise HTTPException(exc.status, exc.detail) from exc


async def intercept_reply(bot_id: str, event: FeishuMessageEvent) -> bool:
    """Run before batching, never infer an answer from uncorrelated prose."""
    from ... import feishu_bot as bot

    inbox = answers.inbox()
    if event.parent_id and any(
        (card.bot_id, card.app_id, card.chat_id, card.message_id)
        == (bot_id, event.app_id, event.chat_id, event.parent_id)
        for question in inbox.questions.values()
        for card in question.retired_cards
    ):
        return True  # stale correlated reply must never enter ordinary batching
    explicit = event.text.strip().split(maxsplit=2)
    ref = explicit[1] if len(explicit) >= 2 and explicit[0] == "/answer" else None
    q = next(
        (
            q
            for q in inbox.questions.values()
            if q.mirror
            and q.mirror.bot_id == bot_id
            and (
                (ref is not None and q.question_ref == ref)
                or (event.parent_id and q.mirror.message_id == event.parent_id)
            )
        ),
        None,
    )
    if q is None:
        return ref is not None  # explicit unknown answer never becomes a prompt
    try:
        effective, binding = current_binding(q)
        if (event.chat_type, event.app_id, event.chat_id, event.sender_open_id) != (
            "p2p",
            effective.app_id,
            binding.chat_id,
            binding.sender_open_id,
        ):
            raise InboxError(403, "Reply binding mismatch")
        if not bot._message_matches_binding_time(event, binding) or q.expires_at <= utc_now():
            raise InboxError(409, "Reply expired")
        text = explicit[2] if ref and len(explicit) == 3 else "" if ref else event.text.strip()
        await answers.admit(
            q,
            User(open_id=binding.owner.open_id, name="Feishu", email=binding.owner.email),
            QuestionAnswerCreate(
                call_id=f"reply:{bot_id}:{hashlib.sha256(event.message_id.encode()).hexdigest()}",
                selected=[text],
            ),
            source="feishu",
            mirror_send_uuid=q.mirror.send_uuid if q.mirror else None,
        )
    except (InboxError, ValueError):
        return True
    return True


def register_card_routes(router: APIRouter) -> None:
    @router.post("/bots/{bot_id}/card-actions")
    async def callback(bot_id: str, request: Request) -> dict[str, Any]:
        from ... import feishu_bot as bot

        # Trust scheme only after deployment's configured proxy middleware.
        if request.url.scheme != "https":
            raise HTTPException(400, "HTTPS required")
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
            raise HTTPException(415, "JSON required")
        try:
            effective = bot._pool.effective(bot_id)
        except FeishuBotPoolError:
            raise HTTPException(403, "Bot unavailable") from None
        if len(bot_id) > 128 or (bot_id not in _rates and len(_rates) >= 128):
            raise HTTPException(429, "Callback capacity limit")
        bucket = _rates.setdefault(bot_id, deque())
        now = time.monotonic()
        while bucket and now - bucket[0] > 60:
            bucket.popleft()
        if len(bucket) >= 60:
            raise HTTPException(429, "Callback rate limit")
        bucket.append(now)
        raw = bytearray()
        try:
            async with asyncio.timeout(1):
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > 65536:
                        raise HTTPException(413, "Callback too large")
                    raw.extend(chunk)
        except TimeoutError:
            raise HTTPException(408, "Callback read timeout") from None
        try:
            effective = bot._pool.effective(bot_id)
        except FeishuBotPoolError:
            raise HTTPException(403, "Bot unavailable") from None
        payload = _decode(bytes(raw), request.headers, effective)
        if payload.get("type") == "url_verification":
            challenge = payload.get("challenge")
            if not isinstance(challenge, str) or not 1 <= len(challenge) <= 256:
                raise HTTPException(400, "Invalid URL challenge")
            return {"challenge": challenge}
        inbox = answers.inbox()
        nonce_key = f"{bot_id}:{hashlib.sha256(request.headers['x-lark-request-nonce'].encode()).hexdigest()}"
        body_digest = hashlib.sha256(bytes(raw)).hexdigest()
        async with inbox._lock:
            inbox.callback_nonces = {
                k: v
                for k, v in inbox.callback_nonces.items()
                if float(v["expires_at"]) > time.time()
            }
            previous = inbox.callback_nonces.get(nonce_key)
            if previous and previous["fingerprint"] != body_digest:
                raise HTTPException(409, "Callback nonce reused with changed body")
            if not previous:
                inbox.callback_nonces[nonce_key] = {
                    "fingerprint": body_digest,
                    "expires_at": str(time.time() + 600),
                }
                inbox._save()
        try:
            async with asyncio.timeout(1.5):
                return await handle_action(bot_id, payload)
        except TimeoutError:
            raise HTTPException(503, "Question admission is busy; retry explicitly") from None
