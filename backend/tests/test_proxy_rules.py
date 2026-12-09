"""Checks for the shared proxy decision and the HTTPX client factory built on it."""

from __future__ import annotations

from typing import Mapping, Optional
from urllib.parse import urlsplit

import httpx
import pytest

from claude_hub.services.proxy_rules import (
    bypasses_proxy,
    create_async_client,
    environment_proxy_for_url,
)

# Corporate Linux images ship these IPv6 CIDR entries next to the ordinary
# private ranges. HTTPX 0.28 cannot translate them into URL patterns, so a
# client that lets HTTPX read NO_PROXY fails while it is being constructed.
POISONED_NO_PROXY = (
    "localhost,.example.invalid,example.invalid,127.0.0.1,127.0.0.0/8,169.254.0.0/16,"
    "172.16.0.0/12,192.168.0.0/16,10.0.0.0/8,::1,fe80::/10,fd00::/8"
)
PROXY_URL = "http://sys-proxy.example.test:8118"
_PROXY_ENV_NAMES = (
    "http_proxy",
    "HTTP_PROXY",
    "https_proxy",
    "HTTPS_PROXY",
    "all_proxy",
    "ALL_PROXY",
    "no_proxy",
    "NO_PROXY",
)


def resolved_proxy(client: httpx.AsyncClient, url: str) -> Optional[str]:
    """Report the proxy origin an existing client would dial for ``url``."""
    pool = getattr(client._transport_for_url(httpx.URL(url)), "_pool", None)
    proxy_url = getattr(pool, "_proxy_url", None)
    if proxy_url is None:
        return None
    return f"{proxy_url.scheme.decode()}://{proxy_url.host.decode()}:{proxy_url.port}"


def apply_poisoned_proxy_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reproduce the deployment environment that breaks HTTPX client construction."""
    for name in _PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("http_proxy", PROXY_URL)
    monkeypatch.setenv("https_proxy", PROXY_URL)
    monkeypatch.setenv("no_proxy", POISONED_NO_PROXY)


def test_poisoned_no_proxy_still_breaks_a_default_httpx_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apply_poisoned_proxy_environment(monkeypatch)

    with pytest.raises(httpx.InvalidURL):
        httpx.AsyncClient(base_url="https://open.feishu.cn", timeout=15.0)


def test_factory_builds_a_proxied_client_under_the_poisoned_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apply_poisoned_proxy_environment(monkeypatch)

    client = create_async_client("https://open.feishu.cn", timeout=15.0)

    assert resolved_proxy(client, "https://open.feishu.cn/open-apis/x") == PROXY_URL
    assert client.trust_env is True


def test_factory_builds_a_direct_client_for_bypassed_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apply_poisoned_proxy_environment(monkeypatch)

    for bypassed in (
        "https://internal.example.invalid",
        "http://10.1.2.3:9000",
        "http://[fd00::1]",
    ):
        client = create_async_client(bypassed, timeout=1.0)
        assert resolved_proxy(client, bypassed) is None, bypassed
        # Environment CA settings must survive the transport that suppresses
        # HTTPX's proxy mounts.
        assert client.trust_env is True


def test_real_world_no_proxy_routes_public_and_internal_targets() -> None:
    proxies: Mapping[str, str] = {
        "http": PROXY_URL,
        "https": PROXY_URL,
        "no": POISONED_NO_PROXY,
    }

    assert environment_proxy_for_url("https://open.feishu.cn/open-apis/x", proxies) == PROXY_URL
    assert environment_proxy_for_url("https://api.anthropic.com", proxies) == PROXY_URL
    assert environment_proxy_for_url("https://internal.example.invalid/a", proxies) is None
    assert environment_proxy_for_url("http://127.0.0.1:8173/", proxies) is None
    assert environment_proxy_for_url("http://[fd00::1]/", proxies) is None
    assert environment_proxy_for_url("http://[fe80::1]/", proxies) is None
    assert environment_proxy_for_url("http://10.1.2.3/", proxies) is None
    assert environment_proxy_for_url("http://localhost:5173/", proxies) is None


def test_environment_proxy_prefers_the_scheme_then_the_catch_all() -> None:
    assert environment_proxy_for_url("https://a.example", {"https": "http://s:1"}) == "http://s:1"
    assert environment_proxy_for_url("https://a.example", {"all": "http://a:2"}) == "http://a:2"
    assert (
        environment_proxy_for_url("https://a.example", {"https": "http://s:1", "all": "http://a:2"})
        == "http://s:1"
    )
    assert environment_proxy_for_url("https://a.example", {"https": "   "}) is None
    assert environment_proxy_for_url("https://a.example", {}) is None


def test_environment_proxy_requires_an_absolute_http_url() -> None:
    for rejected in ("open.feishu.cn", "/open-apis", "ftp://host/x", "https:///x"):
        with pytest.raises(ValueError):
            environment_proxy_for_url(rejected, {"https": PROXY_URL})


def test_no_proxy_entry_matching_keeps_its_published_rules() -> None:
    def bypassed(url: str, no_proxy: Optional[str]) -> bool:
        return bypasses_proxy(urlsplit(url), no_proxy)

    assert bypassed("https://anything.example", "*") is True
    assert bypassed("https://a.example", "") is False
    assert bypassed("https://a.example", None) is False
    # Suffix forms, case and a trailing dot all name the same domain.
    assert bypassed("https://api.a.example", ".a.example") is True
    assert bypassed("https://api.a.example", "*.a.example") is True
    assert bypassed("https://API.A.Example.", "a.example") is True
    assert bypassed("https://nota.example", "a.example") is False
    # A port on the entry restricts the match to that port.
    assert bypassed("https://a.example:8443", "a.example:8443") is True
    assert bypassed("https://a.example:8443", "a.example:9000") is False
    assert bypassed("https://a.example", "a.example:443") is True
    assert bypassed("http://a.example", "a.example:80") is True
    # Bracketed IPv6 entries, with and without a port.
    assert bypassed("http://[fd00::1]:8080", "[fd00::1]:8080") is True
    assert bypassed("http://[fd00::1]:8080", "[fd00::1]:9090") is False
    assert bypassed("http://[fd00::1]", "[fd00::/8]") is True
    # CIDR entries for both families.
    assert bypassed("http://10.1.2.3", "10.0.0.0/8") is True
    assert bypassed("http://11.1.2.3", "10.0.0.0/8") is False
    assert bypassed("http://[fe80::abcd]", "fe80::/10") is True
    assert bypassed("http://[2001:db8::1]", "fe80::/10") is False


def test_with_proxy_env_aliases_strips_empty_and_trailing_no_proxy_entries() -> None:
    from claude_hub.services.proxy_rules import normalize_no_proxy, with_proxy_env_aliases

    dirty = "localhost,127.0.0.1,::1,                  "
    assert normalize_no_proxy(dirty) == "localhost,127.0.0.1,::1"
    assert normalize_no_proxy(" , localhost , , .internal.example , ") == (
        "localhost,.internal.example"
    )
    aliased = with_proxy_env_aliases({"no_proxy": dirty})
    assert aliased["no_proxy"] == "localhost,127.0.0.1,::1"
    assert aliased["NO_PROXY"] == "localhost,127.0.0.1,::1"


@pytest.mark.asyncio
async def test_create_async_client_reuses_ssl_context_and_invalidates_on_cert_env(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import ssl
    from collections import OrderedDict
    from pathlib import Path

    import certifi

    from claude_hub.services import proxy_rules

    apply_poisoned_proxy_environment(monkeypatch)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(proxy_rules, "_SSL_CONTEXT_CACHE", OrderedDict())

    real_create_default_context = ssl.create_default_context
    calls: list[tuple[str | None, str | None]] = []

    def spy_create_default_context(
        purpose: ssl.Purpose = ssl.Purpose.SERVER_AUTH,
        *,
        cafile: str | None = None,
        capath: str | None = None,
        cadata: str | bytes | None = None,
    ) -> ssl.SSLContext:
        calls.append((cafile, capath))
        return real_create_default_context(purpose, cafile=cafile, capath=capath, cadata=cadata)

    monkeypatch.setattr(ssl, "create_default_context", spy_create_default_context)

    proxied_1 = create_async_client("https://open.feishu.cn", timeout=15.0)
    proxied_2 = create_async_client("https://open.feishu.cn", timeout=15.0)
    direct_1 = create_async_client("https://internal.example.invalid", timeout=1.0)
    assert len(calls) == 1
    default_ctx = proxy_rules.default_ssl_context()
    assert len(calls) == 1

    def pool_ssl_ctx(client: httpx.AsyncClient, url: str) -> ssl.SSLContext:
        pool = getattr(client._transport_for_url(httpx.URL(url)), "_pool")
        ctx = getattr(pool, "_ssl_context")
        assert isinstance(ctx, ssl.SSLContext)
        return ctx

    assert pool_ssl_ctx(proxied_1, "https://open.feishu.cn/x") is default_ctx
    assert pool_ssl_ctx(proxied_2, "https://open.feishu.cn/x") is default_ctx
    assert pool_ssl_ctx(direct_1, "https://internal.example.invalid/x") is default_ctx

    custom_ca = Path(tmp_path) / "custom-ca.pem"
    shutil.copyfile(certifi.where(), custom_ca)
    monkeypatch.setenv("SSL_CERT_FILE", str(custom_ca))

    proxied_custom_1 = create_async_client("https://open.feishu.cn", timeout=15.0)
    direct_custom_1 = create_async_client("https://internal.example.invalid", timeout=1.0)
    assert len(calls) == 2
    assert calls[-1] == (str(custom_ca), None)
    custom_ctx = pool_ssl_ctx(proxied_custom_1, "https://open.feishu.cn/x")
    assert custom_ctx is not default_ctx
    assert pool_ssl_ctx(direct_custom_1, "https://internal.example.invalid/x") is custom_ctx

    # Rotating SSL_CERT_FILE in place on disk (same env path, updated stat) invalidates the cache.
    import os
    import threading

    custom_ca.write_bytes(custom_ca.read_bytes() + b"\n")
    os.utime(
        custom_ca,
        ns=(custom_ca.stat().st_atime_ns, custom_ca.stat().st_mtime_ns + 1_000_000),
    )
    rotated_ca_client = create_async_client("https://open.feishu.cn", timeout=15.0)
    assert len(calls) == 3
    assert calls[-1] == (str(custom_ca), None)
    rotated_ctx = pool_ssl_ctx(rotated_ca_client, "https://open.feishu.cn/x")
    assert rotated_ctx is not custom_ctx

    # Distinct threads receive thread-local SSLContext instances (safe against set_alpn_protocols).
    worker_contexts: list[ssl.SSLContext] = []

    def load_in_worker() -> None:
        worker_contexts.append(proxy_rules.default_ssl_context())
        worker_contexts.append(proxy_rules.default_ssl_context())

    worker = threading.Thread(target=load_in_worker)
    worker.start()
    worker.join()
    assert len(worker_contexts) == 2
    assert worker_contexts[0] is worker_contexts[1]
    assert worker_contexts[0] is not rotated_ctx

    # Switching SSL_CERT_DIR after clearing SSL_CERT_FILE invalidates the cache key too.
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    cert_dir_client = create_async_client("https://open.feishu.cn", timeout=15.0)
    assert len(calls) == 5
    assert calls[-1] == (None, str(tmp_path))
    assert pool_ssl_ctx(cert_dir_client, "https://open.feishu.cn/x") is not rotated_ctx

    # Explicit verify=False bypasses the cached verified SSLContext cleanly.
    unverified = create_async_client("https://internal.example.invalid", timeout=1.0, verify=False)
    assert pool_ssl_ctx(unverified, "https://internal.example.invalid/x").verify_mode == (
        ssl.CERT_NONE
    )

    for c in (
        proxied_1,
        proxied_2,
        direct_1,
        proxied_custom_1,
        direct_custom_1,
        rotated_ca_client,
        cert_dir_client,
        unverified,
    ):
        await c.aclose()
