"""Feishu web-session client, QR login state machine, gateway caller, and msg-frontier WebSocket listener.

Web-session protocol client
(``client.go``, ``messages.go``, ``feed.go``, ``reactions.go``, ``threads.go``, ``push.go``).
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import gzip
import hashlib
import http.cookiejar
import json
import logging
import random
import re
import string
import time
import uuid
import weakref
import zlib
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Mapping, Sequence
from urllib.parse import quote, urlencode, urlparse, urlsplit

import httpx

from claude_hub.services import proxy_rules as _proxy_rules
from claude_hub.services.feishu_bot import (
    FeishuBotConfigurationError,
    FeishuBotError,
    FeishuDeliveryUncertainError,
)
from claude_hub.services.feishu_web_session.codec import command_of, decode, encode
from claude_hub.services.feishu_web_session.qr import (
    QRCodeMatrix,
    encode_qr_matrix,
    render_qr_svg_data_url,
    render_qr_unicode,
)
from claude_hub.services.feishu_web_session.rich import (
    FEED_INBOX,
    REACT_ON_IT,
    TYPE_POST,
    TYPE_TEXT,
    FeedPage,
    WebChat,
    WebChatter,
    WebMessage,
    WebOut,
    _i64,
    _num,
    _str,
    chat_of,
    feed_page_of,
    message_of,
    rich_blocks,
    rich_text,
)
from claude_hub.services.feishu_web_session.store import (
    FeishuWebSession,
    FeishuWebSessionStore,
    get_feishu_web_session_store,
    normalize_web_region,
)
from claude_hub.services.proxy_rules import (
    SslContextCacheKey,
    create_async_client,
    environment_proxy_for_url,
    ssl_context_cache_key,
)

_DEFAULT_CREATE_ASYNC_CLIENT = create_async_client
_MAX_POOLED_HTTP_CLIENTS_PER_LOOP = 8
_TimeoutCacheKey = float | tuple[float | None, float | None, float | None, float | None]
_LoopPoolKey = tuple[str | None, SslContextCacheKey, _TimeoutCacheKey]
_LOOP_POOLED_HTTP_CLIENTS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, OrderedDict[_LoopPoolKey, httpx.AsyncClient]
] = weakref.WeakKeyDictionary()
_IN_FLIGHT_POOLED_CLIENTS: weakref.WeakKeyDictionary[httpx.AsyncClient, int] = (
    weakref.WeakKeyDictionary()
)


class _NullCookieJar(http.cookiejar.CookieJar):
    """Stateless cookie jar so shared HTTPX clients never retain or inject cookies."""

    def extract_cookies(self, response: Any, request: Any) -> None:
        return None

    def add_cookie_header(self, request: Any) -> None:
        return None

    def set_cookie(self, cookie: Any) -> None:
        return None


def _timeout_cache_key(timeout: float | httpx.Timeout) -> _TimeoutCacheKey:
    if isinstance(timeout, httpx.Timeout):
        return (timeout.connect, timeout.read, timeout.write, timeout.pool)
    return float(timeout)


async def close_pooled_feishu_http_clients(
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """Close and clear pooled Feishu web HTTP clients bound to ``loop``."""
    target_loop = loop
    if target_loop is None:
        try:
            target_loop = asyncio.get_running_loop()
        except RuntimeError:
            return
    pool = _LOOP_POOLED_HTTP_CLIENTS.pop(target_loop, None)
    if not pool:
        return
    clients = [client for client in pool.values() if not client.is_closed]
    pool.clear()
    if clients:
        await asyncio.gather(*(client.aclose() for client in clients), return_exceptions=True)


async def _aclose_clients(clients: Sequence[httpx.AsyncClient]) -> None:
    await asyncio.gather(
        *(client.aclose() for client in clients if not client.is_closed),
        return_exceptions=True,
    )


def reset_pooled_feishu_http_clients_sync() -> None:
    """Synchronously close any idle pooled Feishu web HTTP clients on teardown."""
    if not _LOOP_POOLED_HTTP_CLIENTS:
        return
    items = list(_LOOP_POOLED_HTTP_CLIENTS.items())
    _LOOP_POOLED_HTTP_CLIENTS.clear()
    closed_loop_clients: list[httpx.AsyncClient] = []
    for loop, pool in items:
        clients = [client for client in pool.values() if not client.is_closed]
        pool.clear()
        if not clients:
            continue
        if not loop.is_closed() and not loop.is_running():
            try:
                loop.run_until_complete(_aclose_clients(clients))
                continue
            except Exception:
                pass
        if loop.is_closed():
            closed_loop_clients.extend(c for c in clients if not c.is_closed)
    if closed_loop_clients:
        try:
            asyncio.run(_aclose_clients(closed_loop_clients))
        except Exception:
            pass


atexit.register(reset_pooled_feishu_http_clients_sync)

logger = logging.getLogger(__name__)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)

CMD_ACK = 1
CMD_HEARTBEAT = 4
CMD_PUSH_MESSAGES = 6

_TEA_APP_ID_RE = re.compile(rb"""teaAppId["']?\s*:\s*["']?(\d+)""")
_APP_KEY_RE = re.compile(rb"""appKey:\s*"(.*?)" """)
_APP_KEY_FALLBACK_RE = re.compile(rb"""appKey["']?\s*:\s*["']([^"']+)["']""")
_USER_ID_JSON_RE = re.compile(r'"user"\s*:\s*\{[^{}]*?"id"\s*:\s*"?(\d+)"?')


class FeishuWebSessionError(FeishuBotError):
    """Base error for Feishu web-session operations."""


class FeishuWebChatModeUnavailableError(FeishuWebSessionError):
    """Chat mode could not be read before submitting a threaded reply."""


class FeishuWebSignedOutError(FeishuBotConfigurationError, FeishuWebSessionError):
    """Raised when the Feishu web session is missing or expired (`ErrSignedOut`)."""


class FeishuWebGatewayError(FeishuWebSessionError):
    """Raised when the Feishu web gateway returns a definite HTTP or status error."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        gateway_status: int = 0,
        diagnostics: Mapping[str, Any] | None = None,
    ) -> None:
        self.diagnostics = dict(diagnostics or {})
        if self.diagnostics:
            message += " " + json.dumps(self.diagnostics, sort_keys=True, separators=(",", ":"))
        super().__init__(message)
        self.status_code = status_code
        self.gateway_status = gateway_status


# Response text can echo credentials or message content. Retain only protocol
# vocabulary, never arbitrary response prose, IDs, quoted values or opaque tokens.
_ERROR_WORDS = frozenset(
    "bad request invalid parameter parameters param argument arguments required missing "
    "unsupported forbidden permission denied unauthorized expired not found failed failure "
    "error illegal mismatch root parent thread chat message reply content type version cid "
    "rootId parentId threadId chatId isReplyInThread check validation validate status code "
    "internal server gateway timeout unavailable too many requests rate limit exceeded "
    "must be in of for and or cannot empty length size malformed".lower().split()
)


def _gateway_text_summary(value: str) -> str:
    # Bound before regex processing. No raw body is included in logging or errors.
    words = re.findall(r"[A-Za-z]+|[^A-Za-z\s]+", value[:2048])
    return " ".join(word if word.lower() in _ERROR_WORDS else "[redacted]" for word in words)[:256]


def _gateway_rejection_diagnostics(
    response: httpx.Response,
    body: Mapping[str, Any],
    cmd: int,
) -> dict[str, Any]:
    details: dict[str, Any] = {
        "http_status": response.status_code,
        "cmd": cmd,
        "type": body.get("type") if isinstance(body.get("type"), int) else None,
        "has_root_id": bool(body.get("rootId")),
        "has_parent_id": bool(body.get("parentId")),
        "root_equals_parent": bool(body.get("rootId"))
        and body.get("rootId") == body.get("parentId"),
        "is_reply_in_thread": body.get("isReplyInThread") is True,
    }
    log_id = response.headers.get("x-tt-logid", "")
    if log_id:
        details["x_tt_logid"] = (
            log_id if re.fullmatch(r"[A-Fa-f0-9]{16,64}", log_id) else "[redacted]"
        )
    raw = response.content[:65536]
    payload = raw
    try:
        packet = decode("Packet", raw)
        if "status" in packet:
            details["packet_status"] = _num(packet["status"])
        if "payload" in packet:
            payload = base64.b64decode(packet["payload"], validate=True)
            details["payload_format"] = "Packet"
    except Exception:
        pass
    # Error payloads vary by gateway. Best-effort Status/JSON decoding must not
    # mask the original HTTP failure or emit undecodable binary as text.
    error: Mapping[str, Any] = {}
    try:
        status = decode("Status", payload)
        if "code" in status or "msg" in status:
            error = status
            details["payload_format"] = "Status"
    except Exception:
        pass
    if not error:
        try:
            parsed = json.loads(payload)
            if isinstance(parsed, Mapping):
                error = parsed
                details["payload_format"] = "JSON"
        except (ValueError, UnicodeError, RecursionError):
            pass
    code = error.get("code")
    if isinstance(code, int) and not isinstance(code, bool) and -(1 << 31) <= code < (1 << 32):
        details["error_code"] = code
    text = error.get("msg") or error.get("message") or error.get("error")
    if isinstance(text, str):
        details["error_summary"] = _gateway_text_summary(text)
    elif not error and "packet_status" not in details:
        details["payload_format"] = "unrecognized"
        if response.headers.get("content-type", "").split(";", 1)[0] == "text/plain":
            details["error_summary"] = _gateway_text_summary(
                payload.decode("utf-8", errors="replace")
            )
    return details


class FeishuWebQRLoginExpiredError(FeishuWebSessionError):
    """Raised when a QR login flow expires or is cancelled on the phone."""


@dataclass(frozen=True)
class WebTopic:
    """A thread/topic's state from ``PullThreadsByIDsResponse``."""

    id: str
    chat: str
    last: int = -1
    start: int = 0
    replies: int = 0
    latest_reply_s: int = 0


@dataclass(frozen=True)
class PushedMessage:
    """One message delivered over the ``msg-frontier`` WebSocket long connection."""

    message: WebMessage
    chat_type: int = 0
    at_me: bool = False
    removed: bool = False


@dataclass
class FeishuWebQRLoginSession:
    """An active QR sign-in flow initiated via ``/accounts/qrlogin/init``."""

    login_id: str
    region: str
    token: str
    flow: str
    qr_content: str
    qr_matrix: QRCodeMatrix
    qr_unicode: str
    qr_svg_data_url: str
    expires_at: float
    cookies: dict[str, str]
    cancelled: bool = False
    store_generation: int | None = None

    def cancel(self) -> None:
        self.cancelled = True

    def __repr__(self) -> str:
        return (
            f"FeishuWebQRLoginSession(login_id={self.login_id!r}, region={self.region!r}, "
            f"expires_at={self.expires_at!r}, cookies='[REDACTED]')"
        )

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "login_id": self.login_id,
            "region": self.region,
            "qr_content": self.qr_content,
            "qr": self.qr_matrix.to_dict(),
            "qr_unicode": self.qr_unicode,
            "qr_svg_data_url": self.qr_svg_data_url,
            "expires_at": self.expires_at,
            "poll_interval_seconds": 2.0,
            "hint": "用飞书 App 扫码，在手机上确认登录",
        }


_OPENAPI_PREFIXES = ("om_", "oc_", "ou_", "on_", "omt_", "cli_")


def is_web_entity_id(value: str | None) -> bool:
    """Return True if ``value`` is a Feishu web-gateway entity ID (not an OpenAPI ``om_``/``oc_`` ID)."""
    clean = (value or "").strip()
    if not clean:
        return False
    return not clean.startswith(_OPENAPI_PREFIXES)


def _require_web_entity_id(value: str | None, *, kind: str) -> str:
    clean = (value or "").strip()
    if not clean:
        raise FeishuWebSessionError(f"missing web {kind} ID")
    if not is_web_entity_id(clean):
        raise FeishuWebSessionError(
            f"OpenAPI {kind} ID {clean!r} cannot be sent to the Feishu web gateway; "
            "a numeric web ID is required"
        )
    return clean


def feishu_host(hostname: str) -> bool:
    """Return True if ``hostname`` is a Feishu or Lark domain (including tenant subdomains)."""
    h = (hostname or "").strip().lower().rstrip(".")
    if not h:
        return False
    for d in ("feishu.cn", "larkoffice.com", "larksuite.com"):
        if h == d or h.endswith("." + d):
            return True
    return False


def carry_cookies(
    jar: dict[str, dict[str, str]],
    url: str | httpx.URL,
    cookies: Mapping[str, str],
) -> None:
    """Give an HTTPS redirect to a Feishu/Lark tenant domain host-only session cookies if it has none yet."""
    parsed = urlparse(str(url))
    scheme = (parsed.scheme or "").strip().lower()
    if scheme != "https":
        return
    host = (parsed.hostname or "").strip().lower()
    if not feishu_host(host) or host in jar and jar[host]:
        return
    jar[host] = {str(k): str(v) for k, v in cookies.items() if str(k) and v is not None}


def cookie_header_from_map(cookies: Mapping[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v is not None)


def build_frontier_frame(packet: Mapping[str, Any], *, now_ms: int | None = None) -> bytes:
    """Encode a ``Packet`` inside a ``msg-frontier`` WebSocket ``Frame``."""
    raw_packet = encode("Packet", packet)
    ms = now_ms if now_ms is not None else int(time.time() * 1000)
    sec = ms // 1000
    return encode(
        "Frame",
        {
            "seqid": sec,
            "logid": sec,
            "service": 1,
            "method": 1,
            "headers": [{"key": "x-request-time", "value": str(ms)}],
            "payloadType": "pb",
            "payload": base64.b64encode(raw_packet).decode("ascii"),
        },
    )


def parse_frontier_frame(
    raw: bytes,
) -> tuple[bytes | None, int, list[PushedMessage]]:
    """Decode one ``msg-frontier`` binary frame into ``(ack_frame_bytes, cmd, pushed_messages)``."""
    try:
        fr = decode("Frame", raw)
    except ValueError:
        return None, 0, []
    raw_b64 = _str(fr.get("payload"))
    payload = base64.b64decode(raw_b64.encode("ascii")) if raw_b64 else b""
    if _str(fr.get("payloadEncoding")) == "gzip" and payload:
        try:
            payload = gzip.decompress(payload)
        except (OSError, EOFError, zlib.error):
            return None, 0, []
    try:
        pkt = decode("Packet", payload)
    except ValueError:
        return None, 0, []
    sid = _str(pkt.get("sid"))
    ack_bytes: bytes | None = None
    if sid:
        ack_bytes = build_frontier_frame(
            {
                "cmd": CMD_ACK,
                "payloadType": 1,
                "sid": sid,
                "payload": base64.b64encode(b"\x08\x00").decode("ascii"),
            }
        )
    cmd = _num(pkt.get("cmd"))
    if cmd != CMD_PUSH_MESSAGES:
        return ack_bytes, cmd, []

    body_b64 = _str(pkt.get("payload"))
    body = base64.b64decode(body_b64.encode("ascii")) if body_b64 else b""
    try:
        push = decode("PushMessagesRequest", body)
    except ValueError:
        return ack_bytes, cmd, []
    raw_at_me = push.get("messagesAtMe")
    at_me_map: Mapping[str, Any] = raw_at_me if isinstance(raw_at_me, Mapping) else {}
    raw_msgs = push.get("messages")
    msgs_map: Mapping[str, Any] = raw_msgs if isinstance(raw_msgs, Mapping) else {}
    pushed_list: list[PushedMessage] = []
    for key, v in msgs_map.items():
        if not isinstance(v, Mapping):
            continue
        m = message_of(v)
        at = bool(at_me_map.get(key)) or bool(at_me_map.get(m.id))
        removed = bool(v.get("isRemoved")) or (_num(v.get("status")) == 2)
        pushed_list.append(
            PushedMessage(
                message=m,
                chat_type=_num(v.get("chatType")),
                at_me=at,
                removed=removed,
            )
        )
    return ack_bytes, cmd, pushed_list


def compute_frontier_access_key(app_key: str, device_id: str) -> str:
    raw = f"2{app_key}{device_id}f8a69f1719916z".encode("utf-8")
    return hashlib.md5(raw).hexdigest()


class FeishuWebClient:
    """Async client for the Feishu web gateway and QR login protocol."""

    def __init__(
        self,
        store: FeishuWebSessionStore | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 25.0,
    ) -> None:
        self._store = store or get_feishu_web_session_store()
        self._external_http = http_client
        self._timeout = timeout_seconds
        self._tenant_host: str = ""
        self._tenant_of_session_uid: str = ""

    async def __aenter__(self) -> FeishuWebClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close pooled internal HTTP clients bound to the active event loop."""
        await close_pooled_feishu_http_clients()

    @staticmethod
    def _is_client_factory_monkeypatched() -> bool:
        return (
            create_async_client is not _DEFAULT_CREATE_ASYNC_CLIENT
            or _proxy_rules.create_async_client is not _DEFAULT_CREATE_ASYNC_CLIENT
        )

    async def _get_pooled_http_client(self, url: str) -> httpx.AsyncClient:
        running_loop = asyncio.get_running_loop()
        proxy_url = environment_proxy_for_url(url)
        key: _LoopPoolKey = (
            proxy_url,
            ssl_context_cache_key(),
            _timeout_cache_key(self._timeout),
        )
        loop_pool = _LOOP_POOLED_HTTP_CLIENTS.get(running_loop)
        if loop_pool is None:
            loop_pool = OrderedDict()
            _LOOP_POOLED_HTTP_CLIENTS[running_loop] = loop_pool
        else:
            for stale_key, stale_client in list(loop_pool.items()):
                if stale_client.is_closed:
                    loop_pool.pop(stale_key, None)
        existing = loop_pool.get(key)
        if existing is not None and not existing.is_closed:
            loop_pool.move_to_end(key)
            return existing
        parsed = urlsplit(url)
        origin_url = f"{parsed.scheme}://{parsed.netloc}"
        created = create_async_client(
            origin_url,
            timeout=self._timeout,
            follow_redirects=False,
        )
        created.base_url = httpx.URL("")
        created.cookies = _NullCookieJar()
        loop_pool[key] = created
        if len(loop_pool) > _MAX_POOLED_HTTP_CLIENTS_PER_LOOP:
            for cand_key, cand_client in list(loop_pool.items()):
                if len(loop_pool) <= _MAX_POOLED_HTTP_CLIENTS_PER_LOOP:
                    break
                if cand_key == key or _IN_FLIGHT_POOLED_CLIENTS.get(cand_client, 0) > 0:
                    continue
                loop_pool.pop(cand_key, None)
                if not cand_client.is_closed:
                    await cand_client.aclose()
        return created

    @property
    def store(self) -> FeishuWebSessionStore:
        return self._store

    def session(self, *, auto_import_larkx: bool = False) -> FeishuWebSession | None:
        return self._store.load(auto_import_larkx=auto_import_larkx)

    def user_id(self) -> str:
        s = self.session()
        return s.user_id if s is not None else ""

    def set_session(self, sess: FeishuWebSession | None) -> FeishuWebSession | None:
        return self._store.save(sess)

    def logout(self) -> bool:
        return self._store.clear()

    def _require_session(self, session: FeishuWebSession | None = None) -> FeishuWebSession:
        s = session or self.session()
        if s is None or not s.is_valid_structure():
            raise FeishuWebSignedOutError("feishu web session missing or expired")
        return s

    @staticmethod
    def headers(s: FeishuWebSession) -> dict[str, str]:
        origin = f"https://open-dev.{s.domain()}"
        app_id = s.web_app_id or "161471"
        return {
            "user-agent": UA,
            "origin": origin,
            "referer": f"{origin}/",
            "x-appid": app_id,
            "x-source": "web",
            "x-web-version": "3.9.32",
            "x-lgw-os-type": "1",
            "x-lgw-terminal-type": "2",
            "cookie": cookie_header_from_map(s.cookies),
        }

    async def _do_request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        content: bytes | None = None,
        json_body: Any = None,
        follow_redirects: bool = False,
    ) -> httpx.Response:
        if self._external_http is not None:
            return await self._external_http.request(
                method,
                url,
                headers=headers,
                content=content,
                json=json_body,
                follow_redirects=follow_redirects,
            )
        if follow_redirects or self._is_client_factory_monkeypatched():
            async with create_async_client(
                url,
                timeout=self._timeout,
                follow_redirects=follow_redirects,
            ) as client:
                return await client.request(
                    method,
                    url,
                    headers=headers,
                    content=content,
                    json=json_body,
                )
        client = await self._get_pooled_http_client(url)
        _IN_FLIGHT_POOLED_CLIENTS[client] = _IN_FLIGHT_POOLED_CLIENTS.get(client, 0) + 1
        try:
            return await client.request(
                method,
                url,
                headers=headers,
                content=content,
                json=json_body,
            )
        finally:
            remaining = _IN_FLIGHT_POOLED_CLIENTS.get(client, 1) - 1
            if remaining <= 0:
                _IN_FLIGHT_POOLED_CLIENTS.pop(client, None)
            else:
                _IN_FLIGHT_POOLED_CLIENTS[client] = remaining

    async def page(
        self,
        url: str,
        *,
        extra_headers: Mapping[str, str] | None = None,
        session: FeishuWebSession | None = None,
    ) -> tuple[bytes, str]:
        """Fetch an HTML page following redirects across Feishu/Lark tenant hosts with host-only cookies."""
        s = self._require_session(session)
        host_jar: dict[str, dict[str, str]] = {}
        current_url = url
        for _ in range(11):
            parsed = urlparse(current_url)
            scheme = (parsed.scheme or "").strip().lower()
            host = (parsed.hostname or "").strip().lower()
            if scheme == "https":
                carry_cookies(host_jar, current_url, s.cookies)
            req_headers = {"user-agent": UA}
            if extra_headers:
                req_headers.update(extra_headers)
            if scheme == "https" and host in host_jar:
                req_headers["cookie"] = cookie_header_from_map(host_jar[host])
            resp = await self._do_request(
                "GET",
                current_url,
                headers=req_headers,
                follow_redirects=False,
            )
            # Capture any Set-Cookie headers for this HTTPS Feishu host
            if scheme == "https" and feishu_host(host) and resp.cookies:
                bucket = host_jar.setdefault(host, dict(s.cookies))
                for ck_name, ck_val in resp.cookies.items():
                    bucket[ck_name] = ck_val
            if resp.status_code in {301, 302, 303, 307, 308}:
                loc = resp.headers.get("location")
                if not loc:
                    break
                next_url = str(httpx.URL(current_url).join(loc))
                carry_cookies(host_jar, next_url, s.cookies)
                current_url = next_url
                continue
            return resp.content[: 8 << 20], str(resp.url or current_url)
        raise FeishuWebSessionError("stopped after 10 redirects")

    async def tenant_host(self, *, session: FeishuWebSession | None = None) -> str:
        s = self._require_session(session)
        if self._tenant_host and self._tenant_of_session_uid == s.user_id and s.user_id:
            return self._tenant_host
        _, final_url = await self.page(f"https://www.{s.domain()}/messenger/", session=s)
        host = (urlparse(final_url).hostname or "").strip().lower()
        if not host or not feishu_host(host) or host.startswith(("www.", "accounts.")):
            self._store.mark_invalid(s)
            raise FeishuWebSignedOutError("no tenant host: the sign-in page answered")
        self._tenant_host = host
        self._tenant_of_session_uid = s.user_id
        return host

    async def ticket(self, *, session: FeishuWebSession | None = None) -> str:
        """Fetch a ``msg-frontier`` ticket for the session (`GET /suite/passport/frontier_ticket/`)."""
        s = self._require_session(session)
        did = quote(s.effective_device_id(), safe="")
        url = f"https://login.{s.domain()}/suite/passport/frontier_ticket/?local_device_id={did}"
        resp = await self._do_request(
            "GET",
            url,
            headers={
                "cookie": cookie_header_from_map(s.cookies),
                "user-agent": UA,
            },
        )
        if resp.status_code in {401, 403}:
            self._store.mark_invalid(s)
            raise FeishuWebSignedOutError("feishu web session rejected (401/403)")
        if resp.status_code != 200:
            raise FeishuWebGatewayError(
                f"frontier_ticket HTTP {resp.status_code}",
                status_code=resp.status_code,
            )
        try:
            data = resp.json()
        except Exception as exc:
            raise FeishuWebSessionError("frontier_ticket returned non-JSON") from exc
        ticket_val = str(data.get("ticket") or "").strip() if isinstance(data, Mapping) else ""
        if not ticket_val:
            self._store.mark_invalid(s)
            raise FeishuWebSignedOutError("frontier_ticket returned empty ticket")
        return ticket_val

    async def valid(self, *, session: FeishuWebSession | None = None) -> bool:
        """Return True if Feishu accepts the session and issues a frontier ticket."""
        s = session or self.session()
        if s is None or not s.is_valid_structure():
            return False
        try:
            await self.ticket(session=s)
            return True
        except FeishuWebSignedOutError:
            self._store.mark_invalid(s)
            return False

    async def profile(self, *, session: FeishuWebSession | None = None) -> FeishuWebSession:
        """Fetch `/accounts/web/user?app_id=12` and update `user_id` and `name` on the session."""
        s = self._require_session(session)
        url = f"https://internal-api-lark-api.{s.domain()}/accounts/web/user?app_id=12"
        hdrs = self.headers(s)
        hdrs.update(
            {
                "x-app-id": "12",
                "x-api-version": "1.0.8",
                "x-csrf-token": s.effective_csrf_token(),
                "x-device-info": "platform=websdk",
            }
        )
        resp = await self._do_request("GET", url, headers=hdrs)
        if resp.status_code in {401, 403}:
            self._store.mark_invalid(s)
            raise FeishuWebSignedOutError("feishu web profile rejected (401/403)")
        if resp.status_code != 200:
            raise FeishuWebGatewayError(
                f"web user profile HTTP {resp.status_code}",
                status_code=resp.status_code,
            )
        raw_text = resp.text
        try:
            payload = json.loads(raw_text)
        except Exception as exc:
            raise FeishuWebSessionError("web user profile returned non-JSON") from exc
        data = payload.get("data") if isinstance(payload, Mapping) else None
        user = data.get("user") if isinstance(data, Mapping) else None
        if not isinstance(user, Mapping):
            self._store.mark_invalid(s)
            raise FeishuWebSignedOutError("web user profile missing data.user")
        # Extract exact integer digits from raw JSON first so 64-bit user IDs never lose precision
        m_id = _USER_ID_JSON_RE.search(raw_text)
        uid = m_id.group(1) if m_id else _str(user.get("id")).strip()
        if not uid:
            self._store.mark_invalid(s)
            raise FeishuWebSignedOutError("web user profile returned empty user id")
        uname = _str(user.get("name")).strip()
        uopen = _str(user.get("open_id") or user.get("openId")).strip()
        updated = replace(
            s,
            user_id=uid,
            name=uname or s.name,
            open_id=uopen or s.open_id,
        )
        if session is None:
            self._store.save(updated, expected_fingerprint=s.credential_fingerprint())
        return updated

    async def start_login(self, region: str = "feishu") -> FeishuWebQRLoginSession:
        """Initiate a Feishu web QR sign-in flow (`POST /accounts/qrlogin/init`)."""
        initial_store_gen = self._store.generation
        norm_region = normalize_web_region(region)
        dom = "larksuite.com" if norm_region == "lark" else "feishu.cn"
        origin = f"https://accounts.{dom}"
        headers = {
            "User-Agent": UA,
            "Content-Type": "application/json",
            "X-App-Id": "1",
            "X-Api-Version": "1.0.8",
            "X-Device-Info": "platform=websdk",
            "X-Terminal-Type": "2",
            "Origin": origin,
            "Referer": f"{origin}/accounts/page/login?app_id=1",
        }
        resp = await self._do_request(
            "POST",
            f"{origin}/accounts/qrlogin/init",
            headers=headers,
            json_body={"redirect_uri": f"https://open-dev.{dom}/next/messenger"},
        )
        try:
            out = resp.json()
        except Exception as exc:
            raise FeishuWebSessionError("QR sign-in init returned non-JSON") from exc
        if not isinstance(out, Mapping) or _num(out.get("code")) != 0:
            code_val = out.get("code") if isinstance(out, Mapping) else resp.status_code
            raise FeishuWebSessionError(f"QR sign-in did not start (code {code_val})")
        flow = (resp.headers.get("x-flow-key") or "").strip()
        raw_data = out.get("data")
        data: Mapping[str, Any] = raw_data if isinstance(raw_data, Mapping) else {}
        raw_step = data.get("step_info")
        step: Mapping[str, Any] = raw_step if isinstance(raw_step, Mapping) else {}
        token = _str(step.get("token")).strip()
        if not token:
            raise FeishuWebSessionError("QR sign-in returned no token")
        qr_content = json.dumps({"qrlogin": {"token": token}}, separators=(",", ":"))
        matrix = encode_qr_matrix(qr_content)
        cookies = {str(k): str(v) for k, v in resp.cookies.items() if str(k) and v is not None}
        return FeishuWebQRLoginSession(
            login_id=f"qrl_{uuid.uuid4().hex[:16]}",
            region=norm_region,
            token=token,
            flow=flow,
            qr_content=qr_content,
            qr_matrix=matrix,
            qr_unicode=render_qr_unicode(matrix),
            qr_svg_data_url=render_qr_svg_data_url(matrix),
            expires_at=time.time() + 170.0,
            cookies=cookies,
            cancelled=self._store.generation != initial_store_gen,
            store_generation=initial_store_gen,
        )

    def _ensure_qr_login_active(self, qr_login: FeishuWebQRLoginSession) -> None:
        if qr_login.cancelled or time.time() > qr_login.expires_at:
            raise FeishuWebQRLoginExpiredError("QR code expired or cancelled")
        if (
            qr_login.store_generation is not None
            and self._store.generation != qr_login.store_generation
        ):
            qr_login.cancelled = True
            raise FeishuWebQRLoginExpiredError("QR login cancelled by concurrent logout")

    async def poll_login(
        self, qr_login: FeishuWebQRLoginSession
    ) -> tuple[str, FeishuWebSession | None]:
        """Poll `/accounts/qrlogin/polling` once.

        Returns ``("waiting", None)``, ``("done", session)``, or raises
        ``FeishuWebQRLoginExpiredError`` when expired/cancelled.
        """
        if qr_login.store_generation is None:
            qr_login.store_generation = self._store.generation
        self._ensure_qr_login_active(qr_login)
        dom = "larksuite.com" if qr_login.region == "lark" else "feishu.cn"
        origin = f"https://accounts.{dom}"
        headers = {
            "User-Agent": UA,
            "Content-Type": "application/json",
            "X-App-Id": "1",
            "X-Api-Version": "1.0.8",
            "X-Device-Info": "platform=websdk",
            "X-Terminal-Type": "2",
            "Origin": origin,
            "Referer": f"{origin}/accounts/page/login?app_id=1",
        }
        if qr_login.flow:
            headers["X-Flow-Key"] = qr_login.flow
        if qr_login.cookies:
            headers["Cookie"] = cookie_header_from_map(qr_login.cookies)

        resp = await self._do_request(
            "POST",
            f"{origin}/accounts/qrlogin/polling",
            headers=headers,
            json_body={},
        )
        self._ensure_qr_login_active(qr_login)
        for ck_name, ck_val in resp.cookies.items():
            if ck_name and ck_val is not None:
                qr_login.cookies[str(ck_name)] = str(ck_val)
        if new_flow := (resp.headers.get("x-flow-key") or "").strip():
            qr_login.flow = new_flow

        try:
            out = resp.json()
        except Exception:
            out = {}
        data = out.get("data") if isinstance(out, Mapping) else None
        step = data.get("step_info") if isinstance(data, Mapping) else None
        if isinstance(step, Mapping):
            st = _num(step.get("status"))
            if st in {3, 4, 5}:
                qr_login.cancelled = True
                raise FeishuWebQRLoginExpiredError("QR code expired or cancelled")
            raw_cks = step.get("cookies") or (
                data.get("cookies") if isinstance(data, Mapping) else None
            )
            if isinstance(raw_cks, Mapping):
                for k, v in raw_cks.items():
                    if k and v:
                        qr_login.cookies[str(k)] = str(v)

        if not qr_login.cookies.get("session"):
            return "waiting", None

        cookies = dict(qr_login.cookies)
        candidate = FeishuWebSession(
            region=qr_login.region,
            cookies=cookies,
            saved_at=float(int(time.time())),
            device_id=cookies.get("passport_web_did", ""),
            csrf_token=cookies.get("swp_csrf_token", ""),
            source="qr_login",
        )
        # Validate frontier ticket and load user profile
        await self.ticket(session=candidate)
        self._ensure_qr_login_active(qr_login)
        candidate = await self.profile(session=candidate)
        self._ensure_qr_login_active(qr_login)
        try:
            page_bytes, _ = await self.page(
                f"https://open-dev.{dom}/messenger/",
                session=candidate,
            )
            self._ensure_qr_login_active(qr_login)
            m_app = _TEA_APP_ID_RE.search(page_bytes)
            m_key = _APP_KEY_RE.search(page_bytes) or _APP_KEY_FALLBACK_RE.search(page_bytes)
            candidate = replace(
                candidate,
                web_app_id=m_app.group(1).decode("ascii") if m_app else candidate.web_app_id,
                app_key=(
                    m_key.group(1).decode("utf-8", errors="ignore") if m_key else candidate.app_key
                ),
            )
        except FeishuWebQRLoginExpiredError:
            raise
        except Exception:
            pass
        self._ensure_qr_login_active(qr_login)
        saved = self._store.save(
            candidate,
            expected_generation=qr_login.store_generation,
        )
        if saved is None:
            qr_login.cancelled = True
            raise FeishuWebQRLoginExpiredError("QR login cancelled by concurrent logout")
        return "done", saved

    async def call(
        self,
        name: str,
        body: Mapping[str, Any],
        *,
        is_mutation: bool = False,
        session: FeishuWebSession | None = None,
    ) -> dict[str, Any]:
        """Execute a protobuf gateway command on ``POST /im/gateway/`` and decode its response."""
        s = self._require_session(session)
        cmd = command_of(name)
        payload = encode(cmd.request, body)
        packet = encode(
            "Packet",
            {
                "payloadType": 1,
                "cmd": cmd.cmd,
                "cid": str(uuid.uuid4()),
                "payload": base64.b64encode(payload).decode("ascii"),
            },
        )
        hdrs = self.headers(s)
        hdrs.update(
            {
                "content-type": "application/x-protobuf",
                "x-command": str(cmd.cmd),
                "x-command-version": "5.7.0",
                "x-request-id": str(uuid.uuid4()),
            }
        )
        url = f"https://internal-api-lark-api.{s.domain()}/im/gateway/"
        try:
            resp = await self._do_request("POST", url, headers=hdrs, content=packet)
        except (
            httpx.TimeoutException,
            httpx.ReadError,
            httpx.WriteError,
            httpx.RemoteProtocolError,
            httpx.DecodingError,
        ) as exc:
            if is_mutation:
                raise FeishuDeliveryUncertainError(
                    f"Feishu web gateway {name} transport failed after submit ({type(exc).__name__}); "
                    "delivery may have occurred"
                ) from exc
            raise

        raw = resp.content[: 32 << 20]
        if resp.status_code != 200:
            details = _gateway_rejection_diagnostics(resp, body, cmd.cmd)
            error = FeishuWebGatewayError(
                f"web gateway HTTP {resp.status_code} for {name}",
                status_code=resp.status_code,
                gateway_status=_num(details.get("packet_status")),
                diagnostics=details,
            )
            logger.warning("%s", error)
            if resp.status_code in {401, 403}:
                self._store.mark_invalid(s)
                raise FeishuWebSignedOutError(str(error))
            if name == "PutMessageRequest" and resp.status_code in {500, 502, 503, 504}:
                raise FeishuDeliveryUncertainError(
                    f"Feishu web gateway {name} returned HTTP {resp.status_code}; delivery may have occurred"
                ) from error
            raise error
        try:
            p = decode("Packet", raw)
        except Exception as exc:
            if is_mutation:
                raise FeishuDeliveryUncertainError(
                    f"Feishu web gateway {name} returned HTTP 200 with unreadable Packet; "
                    "delivery may have occurred"
                ) from exc
            raise FeishuWebGatewayError(f"decode Packet for {name} failed: {exc}") from exc

        st = _num(p.get("status"))
        if st != 0:
            raise FeishuWebGatewayError(
                f"web gateway status {st} for {name}",
                status_code=200,
                gateway_status=st,
            )
        pl_b64 = _str(p.get("payload"))
        try:
            inner_bytes = base64.b64decode(pl_b64.encode("ascii")) if pl_b64 else b""
            return decode(cmd.response, inner_bytes)
        except Exception as exc:
            if is_mutation:
                raise FeishuDeliveryUncertainError(
                    f"Feishu web gateway {name} returned HTTP 200 with unreadable {cmd.response}; "
                    "delivery may have occurred"
                ) from exc
            raise FeishuWebGatewayError(f"decode {cmd.response} for {name} failed: {exc}") from exc

    async def p2p(self, user_id: str, *, create: bool = False) -> str:
        """Return the web chat ID of the 1v1 DM with ``user_id`` (creating it if ``create=True``)."""
        out = await self.call("CheckP2PChatsExistByUserRequest", {"chatterIds": [user_id]})
        m = out.get("chatterChatMap")
        if isinstance(m, Mapping):
            cid = _str(m.get(user_id))
            if cid and cid != "0":
                return cid
        if not create:
            raise FeishuWebSessionError(f"no direct chat with {user_id}")
        out = await self.call(
            "PutChatRequest",
            {"type": 1, "chatterIds": [user_id]},
            is_mutation=True,
        )
        chat = out.get("chat")
        if isinstance(chat, Mapping):
            cid = _str(chat.get("id"))
            if cid:
                return cid
        raise FeishuWebSessionError("could not open a direct chat")

    async def chats(self, chat_ids: Sequence[str]) -> dict[str, WebChat]:
        ids = [_require_web_entity_id(str(i), kind="chat") for i in chat_ids if str(i).strip()]
        if not ids:
            return {}
        out = await self.call("PullChatsByIdsRequest", {"chatIds": ids})
        res: dict[str, WebChat] = {}
        m = out.get("chats")
        if isinstance(m, Mapping):
            for cid, v in m.items():
                if isinstance(v, Mapping):
                    res[str(cid)] = chat_of(v)
        return res

    async def chatters(self, chatter_ids: Sequence[str]) -> dict[str, WebChatter]:
        ids = [
            _require_web_entity_id(str(i), kind="chatter") for i in chatter_ids if str(i).strip()
        ]
        if not ids:
            return {}
        out = await self.call("PullChattersByIdsRequest", {"chatterIds": ids})
        res: dict[str, WebChatter] = {}
        m = out.get("chatters")
        if isinstance(m, Mapping):
            for uid, v in m.items():
                if isinstance(v, Mapping):
                    res[str(uid)] = WebChatter(
                        id=_str(v.get("id")),
                        name=_str(v.get("name")),
                        type=_num(v.get("type")),
                    )
        return res

    async def chat_members(self, chat_id: str, limit: int = 100) -> dict[str, WebChatter]:
        web_cid = _require_web_entity_id(chat_id, kind="chat")
        out = await self.call(
            "PullChatChattersRequest",
            {"chatId": web_cid, "needChatters": True, "limit": limit},
        )
        res: dict[str, WebChatter] = {}
        m = out.get("chatters")
        if isinstance(m, Mapping):
            for uid, v in m.items():
                if isinstance(v, Mapping):
                    res[str(uid)] = WebChatter(
                        id=_str(v.get("id")),
                        name=_str(v.get("name")),
                        type=_num(v.get("type")),
                    )
        return res

    async def feed_cards(
        self,
        *,
        feed_type: int = FEED_INBOX,
        parent: str = "",
        cursor: int = 0,
        count: int = 30,
    ) -> FeedPage:
        body: dict[str, Any] = {
            "type": feed_type,
            "pullType": 1,
            "count": max(1, min(count, 100)),
            "withMessageEntity": True,
        }
        if cursor > 0:
            body["pullType"] = 2
            body["cursor"] = str(cursor)
        if parent:
            body["parentCardId"] = parent
        out = await self.call("PullFeedCardsRequest", body)
        return feed_page_of(out)

    async def messages_at(self, chat_id: str, positions: Sequence[int]) -> list[WebMessage]:
        web_cid = _require_web_entity_id(chat_id, kind="chat")
        pos_list = [int(p) for p in positions if int(p) >= 0]
        if not pos_list:
            return []
        out = await self.call(
            "PullMessagesByPositionsRequest",
            {"chatId": web_cid, "positions": pos_list},
        )
        res: list[WebMessage] = []
        m = out.get("messages")
        if isinstance(m, Mapping):
            for v in m.values():
                if isinstance(v, Mapping):
                    msg = message_of(v)
                    if not msg.chat_id:
                        msg = replace(msg, chat_id=web_cid)
                    res.append(msg)
        res.sort(key=lambda item: item.position)
        return res

    async def messages_by_id(self, message_ids: Sequence[str]) -> list[WebMessage]:
        ids = [
            _require_web_entity_id(str(i), kind="message") for i in message_ids if str(i).strip()
        ]
        if not ids:
            return []
        out = await self.call("PullMessagesByIdsRequest", {"messageIds": ids})
        res: list[WebMessage] = []
        m = out.get("messages")
        if isinstance(m, Mapping):
            for v in m.values():
                if isinstance(v, Mapping):
                    res.append(message_of(v))
        return res

    async def topics(self, thread_ids: Sequence[str]) -> dict[str, WebTopic]:
        ids = [_require_web_entity_id(str(i), kind="thread") for i in thread_ids if str(i).strip()]
        if not ids:
            return {}
        out = await self.call("PullThreadsByIDsRequest", {"threadIds": ids})
        res: dict[str, WebTopic] = {}
        ts = out.get("threads")
        if isinstance(ts, Mapping):
            for tid, v in ts.items():
                if isinstance(v, Mapping):
                    replies = _num(v.get("replyCount"))
                    start = _num(v.get("messageStartPosition"))
                    if "lastMessagePosition" in v:
                        last = _num(v["lastMessagePosition"])
                    elif replies > 0:
                        last = start + replies - 1
                    else:
                        last = -1
                    res[str(tid)] = WebTopic(
                        id=_str(v.get("id")) or str(tid),
                        chat=_str(v.get("channelId")),
                        last=last,
                        start=start,
                        replies=replies,
                        latest_reply_s=_i64(v.get("latestReplyTime")),
                    )
        return res

    async def topic_messages(
        self, thread_id: str, chat_id: str, positions: Sequence[int]
    ) -> list[WebMessage]:
        web_tid = _require_web_entity_id(thread_id, kind="thread")
        web_cid = _require_web_entity_id(chat_id, kind="chat")
        pos_list = [int(p) for p in positions if int(p) >= 0]
        if not pos_list:
            return []
        out = await self.call(
            "PullThreadMessagesByPositionsRequest",
            {
                "threadId": web_tid,
                "positions": pos_list,
                "channelId": web_cid,
                "channelType": 1,
            },
        )
        res: list[WebMessage] = []
        ms = out.get("messages")
        if isinstance(ms, Mapping):
            for v in ms.values():
                if isinstance(v, Mapping):
                    m = message_of(v)
                    t_pos = _num(v.get("threadPosition")) if "threadPosition" in v else m.position
                    root_val = m.root_id or (web_tid if m.id != web_tid else "")
                    thread_val = m.thread_id or web_tid
                    chat_val = m.chat_id or web_cid
                    m = replace(
                        m,
                        chat_id=chat_val,
                        root_id=root_val,
                        thread_id=thread_val,
                        topic_position=t_pos,
                    )
                    res.append(m)
        res.sort(key=lambda item: item.topic_position or 0)
        return res

    async def react(self, message_id: str, reaction_type: str = REACT_ON_IT) -> None:
        web_mid = _require_web_entity_id(message_id, kind="message")
        await self.call(
            "PutReactionRequest",
            {"messageId": web_mid, "reactionType": reaction_type},
        )

    async def unreact(self, message_id: str, reaction_type: str = REACT_ON_IT) -> None:
        web_mid = _require_web_entity_id(message_id, kind="message")
        await self.call(
            "DeleteReactionRequest",
            {"messageId": web_mid, "reactionType": reaction_type},
        )

    async def send(self, out: WebOut) -> WebMessage:
        """Send ``out`` as the signed-in user via ``PutMessageRequest``.

        Raises ``FeishuDeliveryUncertainError`` if post-submit transport fails or
        if the gateway returns HTTP 200 without a non-empty message ID.
        """
        web_cid = _require_web_entity_id(out.chat, kind="chat")
        is_post = bool(out.title or len(out.rows) > 1 or len(out.blocks) > 0)
        if not is_post and not out.rows:
            raise ValueError("nothing to send")
        if out.blocks:
            rich, mentions = rich_blocks(out.blocks)
        else:
            rich, mentions = rich_text(out.rows, is_post)

        if is_post:
            typ = TYPE_POST
            content: dict[str, Any] = {"title": out.title, "richText": rich}
        else:
            typ = TYPE_TEXT
            content = {"richText": rich}

        cid = out.cid or str(uuid.uuid4())
        body: dict[str, Any] = {
            "type": typ,
            "chatId": web_cid,
            "cid": cid,
            "version": 1,
            "isNotified": True,
            "content": content,
        }
        if mentions:
            body["atUserIdList"] = mentions
        if out.reply_to is not None:
            parent_id = _require_web_entity_id(out.reply_to.id, kind="message")
            root_id = _require_web_entity_id(
                out.reply_to.root_id or out.reply_to.id,
                kind="message",
            )
            body["parentId"] = parent_id
            body["rootId"] = root_id
            body["isReplyInThread"] = bool(out.in_thread)

        res = await self.call("PutMessageRequest", body, is_mutation=True)
        raw_msg = res.get("message")
        if not isinstance(raw_msg, Mapping):
            raise FeishuDeliveryUncertainError(
                "Feishu web PutMessageRequest returned no message; delivery may have occurred"
            )
        msg = message_of(raw_msg)
        if not msg.id.strip():
            raise FeishuDeliveryUncertainError(
                "Feishu web PutMessageRequest message identity is unavailable; delivery may have occurred"
            )
        return msg


class FeishuWebFrontierListener:
    """Maintains the Feishu web client's ``msg-frontier`` WebSocket long connection (`push.go`)."""

    def __init__(
        self,
        client: FeishuWebClient,
        deliver: Callable[[PushedMessage], Awaitable[None] | None],
        *,
        on_state: Callable[[Exception | None], None] | None = None,
    ) -> None:
        self._client = client
        self._deliver = deliver
        self._on_state = on_state
        self._app_key = ""

    async def ws_url(self) -> str:
        s = self._client._require_session()
        dom = s.domain()
        key = self._app_key or s.app_key
        if not key:
            page_bytes, _ = await self._client.page(f"https://open-dev.{dom}/messenger/", session=s)
            m = _APP_KEY_RE.search(page_bytes) or _APP_KEY_FALLBACK_RE.search(page_bytes)
            if m is None:
                if not await self._client.valid(session=s):
                    raise FeishuWebSignedOutError(
                        "no appKey on the messenger page (session invalid)"
                    )
                raise FeishuWebSessionError("no appKey on the messenger page")
            key = m.group(1).decode("utf-8", errors="ignore")
            self._app_key = key

        ticket = await self._client.ticket(session=s)
        device = s.effective_device_id()
        access_key = compute_frontier_access_key(key, device)
        alphabet = string.ascii_lowercase + string.digits
        rid = "".join(random.choice(alphabet) for _ in range(10))
        params = {
            "accept_encoding": "gzip",
            "sdk_version": "7.72.8",
            "version_code": "7.72.8",
            "type": "sdk_main",
            "platform": "",
            "terminal_type": "2",
            "device_model": "",
            "lark_version": "7.72.0",
            "net_status": "5",
            "lark_env": "online",
            "request_id": rid,
            "aid": "1",
            "fpid": "2",
            "device_id": device,
            "access_key": access_key,
            "ticket": ticket,
        }
        return f"wss://msg-frontier.{dom}/ws/v2?{urlencode(params)}"

    async def handle_raw_frame(
        self, raw: bytes, send_binary: Callable[[bytes], Awaitable[None]]
    ) -> None:
        ack_bytes, _cmd, pushed_list = parse_frontier_frame(raw)
        for pushed in pushed_list:
            res = self._deliver(pushed)
            if asyncio.iscoroutine(res):
                await res
        if ack_bytes is not None:
            try:
                await send_binary(ack_bytes)
            except Exception:
                pass

    async def _once(self, stop_event: asyncio.Event) -> None:
        import websockets

        url = await self.ws_url()
        async with websockets.connect(
            url,
            additional_headers={"User-Agent": UA},
            open_timeout=20.0,
            max_size=64 * 1024 * 1024,
        ) as ws:
            if self._on_state is not None:
                self._on_state(None)

            async def _heartbeat() -> None:
                while not stop_event.is_set():
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=30.0)
                        return
                    except asyncio.TimeoutError:
                        hb = build_frontier_frame({"cmd": CMD_HEARTBEAT, "payloadType": 1})
                        await ws.send(hb)

            hb_task = asyncio.create_task(_heartbeat())
            try:
                while not stop_event.is_set():
                    raw = await asyncio.wait_for(ws.recv(), timeout=180.0)
                    if isinstance(raw, bytes):
                        await self.handle_raw_frame(raw, ws.send)
            finally:
                hb_task.cancel()
                try:
                    await hb_task
                except asyncio.CancelledError:
                    pass

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        stop = stop_event or asyncio.Event()
        backoff = 2.0
        while not stop.is_set():
            started = time.monotonic()
            try:
                await self._once(stop)
            except asyncio.CancelledError:
                raise
            except FeishuWebSignedOutError as exc:
                if self._on_state is not None:
                    self._on_state(exc)
                raise
            except Exception as exc:
                if self._on_state is not None:
                    self._on_state(exc)
                if time.monotonic() - started > 60.0:
                    backoff = 2.0
                self._app_key = ""
                try:
                    await asyncio.wait_for(stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2.0, 120.0)
