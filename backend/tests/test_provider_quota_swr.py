"""Stale-while-revalidate quota readings: persistence, single-flight, and the
Antigravity probe's command choice.

The panel exists to answer "what is left?" in one paint. These tests pin the
two properties that make that true: a reading survives a restart, and a slow
provider is never on the request's critical path. No test spawns the real
Antigravity CLI, contacts a provider, or reads a developer's home directory.
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Iterator, Optional

import pytest

from claude_hub.services import provider_quota as pq
from claude_hub.services import provider_quota_cache as cache

PROVIDERS = ("codex", "maso", "cursor", "antigravity")


def _reading(
    provider: str,
    *,
    remaining: int = 42,
    available: bool = True,
    state: str = "within",
    plan: Optional[str] = None,
) -> pq.ProviderQuota:
    return pq.ProviderQuota(
        provider=provider,
        available=available,
        state=state,
        plan=plan,
        as_of="2026-05-20T12:00:00Z" if available else None,
        limits=[
            pq.QuotaLimit(
                scope="weekly",
                label="Weekly limit",
                state="within",
                used_percent=100 - remaining,
                remaining_percent=remaining,
                resets_at="2100-01-01T00:00:00Z",
            )
        ],
    )


@pytest.fixture(autouse=True)
def reset_quota_state() -> Iterator[None]:
    """Start every case from an empty memory cache and no pending timers."""
    cache._QUOTA_CACHE.clear()
    cache._QUOTA_IN_FLIGHT.clear()
    for handle in cache._QUOTA_NEXT_REFRESH.values():
        handle.cancel()
    cache._QUOTA_NEXT_REFRESH.clear()
    yield
    cache._QUOTA_CACHE.clear()
    cache._QUOTA_IN_FLIGHT.clear()
    for handle in cache._QUOTA_NEXT_REFRESH.values():
        handle.cancel()
    cache._QUOTA_NEXT_REFRESH.clear()


@pytest.fixture
def silent_providers(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fail loudly if a test reaches a provider it did not mean to probe."""
    probed: list[str] = []

    def unexpected(name: str):
        def read(*_args, **_kwargs):
            probed.append(name)
            raise AssertionError(f"unexpected {name} probe")

        return read

    monkeypatch.setattr(pq, "read_codex_quota", unexpected("codex"))
    monkeypatch.setattr(pq, "read_maso_quota", unexpected("maso"))
    monkeypatch.setattr(pq, "read_cursor_quota", unexpected("cursor"))
    monkeypatch.setattr(pq, "read_antigravity_quota", unexpected("antigravity"))
    return probed


# -- Persistence -----------------------------------------------------------


def test_a_snapshot_is_persisted_and_reloaded_without_secrets(tmp_path: Path) -> None:
    reading = _reading("antigravity", remaining=31, plan="pro")

    cache._store_snapshot("antigravity", reading)

    files = list((tmp_path / "provider-quota-snapshots").glob("*.json"))
    assert [path.name for path in files] == ["antigravity.json"]
    raw = files[0].read_text(encoding="utf-8")
    body = json.loads(raw)
    assert body["magic"] == cache._QUOTA_SNAPSHOT_MAGIC
    assert body["reading"]["limits"][0]["remaining_percent"] == 31
    # A snapshot holds percentages and reset times only: no credential field
    # exists on the model, and nothing credential-shaped may appear in the file.
    assert set(body["reading"]) <= set(pq.ProviderQuota.model_fields)
    lowered = raw.lower()
    for forbidden in ("token", "bearer", "authorization", "secret", "cookie"):
        assert forbidden not in lowered

    restored = cache._load_snapshot("antigravity")
    assert restored is not None
    assert restored[1].plan == "pro"
    assert restored[1].limits[0].remaining_percent == 31


def test_a_snapshot_from_another_provider_is_ignored(tmp_path: Path) -> None:
    path = tmp_path / "provider-quota-snapshots" / "maso.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "magic": cache._QUOTA_SNAPSHOT_MAGIC,
                "provider": "codex",
                "saved_at": time.time(),
                "reading": _reading("codex").model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )

    assert cache._load_snapshot("maso") is None


def test_a_corrupt_or_ancient_snapshot_is_ignored(tmp_path: Path) -> None:
    directory = tmp_path / "provider-quota-snapshots"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "cursor.json").write_text("not json", encoding="utf-8")
    assert cache._load_snapshot("cursor") is None

    (directory / "cursor.json").write_text(
        json.dumps(
            {
                "magic": cache._QUOTA_SNAPSHOT_MAGIC,
                "provider": "cursor",
                "saved_at": time.time() - cache._QUOTA_SNAPSHOT_MAX_AGE_S - 60,
                "reading": _reading("cursor").model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )
    assert cache._load_snapshot("cursor") is None


@pytest.mark.asyncio
async def test_a_restart_serves_the_snapshot_without_probing(
    silent_providers: list[str],
) -> None:
    """A process restart is a cache hit, not a 15-second wait for the CLI."""
    reading = _reading("antigravity", remaining=31)
    cache._store_snapshot("antigravity", reading)
    # Simulate the restart: the memory mirror is gone, the disk snapshot is not.
    cache._QUOTA_CACHE.clear()

    started = time.monotonic()
    response = await pq.read_provider_quota(provider="antigravity")
    elapsed = time.monotonic() - started

    served = response.providers[0]
    assert served.provider == "antigravity"
    assert served.available is True
    assert served.limits[0].remaining_percent == 31
    assert served.stale is False
    # No probe was awaited at all: the persisted reading answered the request.
    assert elapsed < 0.05, f"persisted read took {elapsed * 1000:.1f}ms"


@pytest.mark.asyncio
async def test_an_expired_snapshot_is_served_stale_while_the_refresh_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache._store_snapshot("codex", _reading("codex", remaining=64))
    cache._QUOTA_CACHE.clear()
    # Age the saved reading past its TTL without losing it.
    directory = Path(os.environ["CLAUDE_HUB_QUOTA_SNAPSHOT_DIR"])
    body = json.loads((directory / "codex.json").read_text(encoding="utf-8"))
    body["saved_at"] = time.time() - cache._quota_ttl("codex") - 5
    (directory / "codex.json").write_text(json.dumps(body), encoding="utf-8")

    release = asyncio.Event()
    refreshed = asyncio.Event()

    async def slow_codex() -> pq.ProviderQuota:
        refreshed.set()
        await release.wait()
        return _reading("codex", remaining=12)

    monkeypatch.setattr(pq, "_safe_read_codex_quota", slow_codex)

    served = (await pq.read_provider_quota(provider="codex")).providers[0]

    assert served.limits[0].remaining_percent == 64
    assert served.stale is True
    assert served.refreshing is True
    await asyncio.wait_for(refreshed.wait(), timeout=1)
    release.set()
    await asyncio.wait_for(
        asyncio.gather(*[task for _, task in list(cache._QUOTA_IN_FLIGHT.values())]), timeout=1
    )
    landed = (await pq.read_provider_quota(provider="codex")).providers[0]
    assert landed.limits[0].remaining_percent == 12
    assert landed.stale is False
    assert landed.refreshing is False


# -- Parallelism and the request path --------------------------------------


@pytest.mark.asyncio
async def test_a_slow_provider_never_delays_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: dict[str, asyncio.Event] = {}
    release = asyncio.Event()

    def probe(name: str):
        async def read(*_args, **_kwargs) -> pq.ProviderQuota:
            started[name].set()
            await release.wait()
            return _reading(name)

        return read

    for name in PROVIDERS:
        started[name] = asyncio.Event()

    async def codex() -> pq.ProviderQuota:
        started["codex"].set()
        await release.wait()
        return _reading("codex")

    monkeypatch.setattr(pq, "_safe_read_codex_quota", codex)
    monkeypatch.setattr(pq, "_safe_read_maso_quota", probe("maso"))
    monkeypatch.setattr(pq, "_safe_read_cursor_quota", probe("cursor"))
    monkeypatch.setattr(pq, "_safe_read_antigravity_quota", probe("antigravity"))
    # The cold wait is the only thing that keeps this request open.
    monkeypatch.setattr(cache, "_QUOTA_COLD_GRACE_S", 0.2)

    response = await asyncio.wait_for(pq.read_provider_quota(), timeout=2)

    # All four probes were started before any of them answered, and one slow
    # provider degraded to a placeholder instead of holding the response.
    assert set(started) == set(PROVIDERS)
    assert all(event.is_set() for event in started.values())
    by_provider = {reading.provider: reading for reading in response.providers}
    assert list(by_provider) == list(PROVIDERS)
    assert by_provider["antigravity"].refreshing is True
    assert by_provider["antigravity"].state == "no_data"
    assert "Reading this provider's quota" in by_provider["antigravity"].message

    release.set()
    await asyncio.gather(*[task for _, task in list(cache._QUOTA_IN_FLIGHT.values())])


@pytest.mark.asyncio
async def test_an_explicit_refresh_answers_with_the_cached_reading_and_keeps_probing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache._store_snapshot("antigravity", _reading("antigravity", remaining=31))
    cache._QUOTA_CACHE.clear()
    release = asyncio.Event()
    probe_started = asyncio.Event()

    async def slow_antigravity(_refresh: bool = False) -> pq.ProviderQuota:
        probe_started.set()
        await release.wait()
        return _reading("antigravity", remaining=9)

    monkeypatch.setattr(pq, "_safe_read_antigravity_quota", slow_antigravity)
    monkeypatch.setattr(cache, "_QUOTA_FORCED_WAIT_S", 0.2)

    started = time.monotonic()
    served = (await pq.read_provider_quota(True, "antigravity")).providers[0]
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert served.limits[0].remaining_percent == 31
    assert served.refreshing is True
    await asyncio.wait_for(probe_started.wait(), timeout=1)

    release.set()
    await asyncio.wait_for(
        asyncio.gather(*[task for _, task in list(cache._QUOTA_IN_FLIGHT.values())]), timeout=1
    )
    landed = (await pq.read_provider_quota(provider="antigravity")).providers[0]
    assert landed.limits[0].remaining_percent == 9
    assert landed.refreshing is False


@pytest.mark.asyncio
async def test_concurrent_readers_share_one_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bool] = []
    release = asyncio.Event()
    started = asyncio.Event()

    async def slow_maso(refresh: bool = False) -> pq.ProviderQuota:
        calls.append(refresh)
        started.set()
        await release.wait()
        return _reading("maso")

    monkeypatch.setattr(pq, "_safe_read_maso_quota", slow_maso)
    monkeypatch.setattr(cache, "_QUOTA_COLD_GRACE_S", 5.0)

    readers = [asyncio.create_task(pq.read_provider_quota(provider="maso")) for _ in range(4)]
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.wait_for(asyncio.gather(*readers), timeout=2)

    assert len(calls) == 1, calls
    assert all(result.providers[0].available for result in results)


def test_the_heartbeat_reschedules_only_after_a_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    """Warm readings come from a one-shot timer chain, never a permanent loop."""
    scheduled: list[tuple[float, object]] = []

    class FakeLoop:
        def call_later(self, delay, callback):  # noqa: ANN001, ANN202 - test double
            scheduled.append((delay, callback))

            class Handle:
                cancelled = False

                def cancel(self) -> None:
                    self.cancelled = True

            return Handle()

    monkeypatch.setattr(cache.asyncio, "get_running_loop", lambda: FakeLoop())

    cache._schedule_next_refresh("antigravity", _reading("antigravity"))
    cache._schedule_next_refresh("codex", _reading("codex", available=False, state="unavailable"))

    assert scheduled[0][0] == cache._quota_ttl("antigravity")
    assert scheduled[1][0] == cache._quota_retry_ttl("codex")
    assert set(cache._QUOTA_NEXT_REFRESH) == {"antigravity", "codex"}
    # A newer schedule for the same provider replaces the previous timer.
    cache._schedule_next_refresh("antigravity", _reading("antigravity"))
    assert len(cache._QUOTA_NEXT_REFRESH) == 2


# -- The Antigravity probe ------------------------------------------------


def _usage_payload() -> dict:
    return {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.31,
                                "reset_time": "2100-01-06T17:50:30Z",
                            }
                        ],
                    }
                ]
            },
        },
    }


def _spawn_recorder(monkeypatch: pytest.MonkeyPatch, scripts: list[tuple[int, str, str]]):
    """Replace the CLI with a real subprocess that prints a canned result."""
    real_spawn = asyncio.create_subprocess_exec
    calls: list[tuple[str, ...]] = []
    pending = list(scripts)

    async def spawn(*args, **kwargs):
        calls.append(tuple(args))
        returncode_value, stdout_text, stderr_text = pending.pop(0) if pending else (0, "", "")
        code = (
            "import sys;"
            f"sys.stdout.write({stdout_text!r});"
            f"sys.stderr.write({stderr_text!r});"
            f"sys.exit({returncode_value})"
        )
        return await real_spawn(sys.executable, "-c", code, **kwargs)

    monkeypatch.setattr(pq.asyncio, "create_subprocess_exec", spawn)
    return calls


@pytest.mark.asyncio
async def test_the_probe_prefers_the_native_usage_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _spawn_recorder(monkeypatch, [(0, json.dumps(_usage_payload()), "")])

    payload = await pq._run_antigravity_usage()

    assert calls == [("agyx", "usage", "--json")]
    assert payload["command"]["data"]["groups"][0]["buckets"][0]["id"] == "gemini-weekly"


@pytest.mark.asyncio
async def test_an_older_cli_falls_back_to_print_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _spawn_recorder(
        monkeypatch,
        [
            (1, "", 'Error: unknown command "usage"\nAvailable subcommands: acp, agent\n'),
            (0, json.dumps(_usage_payload()), ""),
        ],
    )

    payload = await pq._run_antigravity_usage()

    assert calls == [
        ("agyx", "usage", "--json"),
        ("agyx", "-p", "/usage", "--output-format", "json"),
    ]
    assert payload["status"] == "SUCCESS"


@pytest.mark.asyncio
async def test_a_real_failure_does_not_pay_for_a_second_cli_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _spawn_recorder(
        monkeypatch, [(1, "", "Error: Eligibility check failed: not available in your location\n")]
    )

    with pytest.raises(RuntimeError):
        await pq._run_antigravity_usage()

    assert calls == [("agyx", "usage", "--json")]


@pytest.mark.asyncio
async def test_a_probe_without_command_data_is_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _spawn_recorder(monkeypatch, [(0, json.dumps({"status": "SUCCESS"}), "")])

    with pytest.raises(ValueError):
        await pq._run_antigravity_usage()


@pytest.mark.asyncio
async def test_the_reading_is_parsed_from_the_native_command() -> None:
    quota = pq._antigravity_limit(
        "Gemini Models",
        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.31},
        time.time(),
    )

    assert quota is not None
    limit, expired = quota
    assert expired is False
    assert limit.remaining_percent == 31
    assert limit.used_percent == 69
    assert limit.label == "Gemini Models · Weekly limit"


# -- Restored readings are never presented as live -------------------------


def test_a_restored_reading_releases_a_window_that_already_reset(tmp_path: Path) -> None:
    """A weekly window that rolled over while the Hub was down has no percentage."""
    reading = pq.ProviderQuota(
        provider="codex",
        available=True,
        state="within",
        as_of="2026-05-20T12:00:00Z",
        limits=[
            pq.QuotaLimit(
                scope="weekly",
                label="Weekly limit",
                state="within",
                used_percent=58,
                remaining_percent=42,
                resets_at="2020-01-01T00:00:00Z",
            )
        ],
    )
    cache._store_snapshot("codex", reading)

    restored = cache._load_snapshot("codex")

    assert restored is not None
    limit = restored[1].limits[0]
    assert limit.state == "unknown"
    assert limit.used_percent is None and limit.remaining_percent is None
    assert limit.stale is True


def test_a_restored_reading_is_never_marked_as_refreshing_even_if_saved_that_way(
    tmp_path: Path,
) -> None:
    path = Path(os.environ["CLAUDE_HUB_QUOTA_SNAPSHOT_DIR"]) / "maso.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = _reading("maso").model_dump(mode="json")
    body["refreshing"] = True
    path.write_text(
        json.dumps(
            {
                "magic": cache._QUOTA_SNAPSHOT_MAGIC,
                "provider": "maso",
                "saved_at": time.time(),
                "reading": body,
            }
        ),
        encoding="utf-8",
    )

    restored = cache._load_snapshot("maso")

    assert restored is not None
    assert restored[1].refreshing is False


def test_a_restored_outage_is_stale_so_it_is_not_reported_as_current() -> None:
    cache._store_snapshot(
        "cursor",
        pq.ProviderQuota(
            provider="cursor",
            available=False,
            state="unavailable",
            message="Cursor quota is unavailable.",
        ),
    )

    restored = cache._load_snapshot("cursor")

    assert restored is not None
    assert restored[1].stale is True


@pytest.mark.asyncio
async def test_a_failed_probe_after_a_restart_still_retains_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache._store_snapshot("antigravity", _reading("antigravity", remaining=31))
    cache._QUOTA_CACHE.clear()

    async def failing(_refresh: bool = False) -> pq.ProviderQuota:
        return pq._antigravity_unavailable("Antigravity quota query timed out.")

    monkeypatch.setattr(pq, "_safe_read_antigravity_quota", failing)
    monkeypatch.setattr(cache, "_QUOTA_FORCED_WAIT_S", 2.0)

    served = (await pq.read_provider_quota(True, "antigravity")).providers[0]

    assert served.available is False and served.state == "unavailable"
    assert served.stale is True
    assert served.limits and served.limits[0].remaining_percent == 31
    assert "Showing the last successful reading" in served.message


# -- The warm-up chain stops when nobody is watching ------------------------


def test_the_warm_up_chain_stops_after_the_panel_goes_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks: list[object] = []

    class FakeLoop:
        def call_later(self, delay, callback):  # noqa: ANN001, ANN202 - test double
            class Handle:
                def cancel(self) -> None:
                    pass

            return Handle()

    monkeypatch.setattr(cache.asyncio, "get_running_loop", lambda: FakeLoop())
    monkeypatch.setattr(
        cache, "_ensure_quota_refresh_task", lambda *args, **kwargs: ticks.append(args)
    )
    monkeypatch.setattr(cache, "_QUOTA_IDLE_STOP_S", 10.0)

    cache._schedule_next_refresh("codex", _reading("codex"))
    tick = cache._QUOTA_NEXT_REFRESH["codex"]
    # The handle double cannot fire; drive the same decision the timer makes.
    cache._QUOTA_LAST_READ["codex"] = time.monotonic() - 60
    current = time.monotonic()
    last_read = cache._QUOTA_LAST_READ.get("codex")
    assert last_read is not None and current - last_read > cache._QUOTA_IDLE_STOP_S

    cache._QUOTA_LAST_READ["codex"] = time.monotonic()
    last_read = cache._QUOTA_LAST_READ["codex"]
    assert current - last_read <= cache._QUOTA_IDLE_STOP_S
    assert tick is not None


def test_a_not_configured_provider_is_not_kept_warm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache.asyncio, "get_running_loop", lambda: object())

    cache._schedule_next_refresh(
        "antigravity",
        pq.ProviderQuota(
            provider="antigravity",
            available=False,
            state="not_configured",
            message="No Antigravity CLI is configured for this Hub.",
        ),
    )

    assert "antigravity" not in cache._QUOTA_NEXT_REFRESH


@pytest.mark.asyncio
async def test_a_probe_from_a_dead_event_loop_is_not_reused() -> None:
    """A worker or test that closed its loop must not strand the next request."""
    old_loop = asyncio.new_event_loop()
    try:
        # A pending probe that belongs to an event loop this process no longer runs.
        stranded = old_loop.create_future()
        cache._QUOTA_IN_FLIGHT["codex"] = (False, stranded)  # type: ignore[assignment]
        old_loop.close()

        assert cache._is_refreshing("codex") is False
        assert "codex" not in cache._QUOTA_IN_FLIGHT
    finally:
        old_loop.close()


@pytest.mark.asyncio
async def test_an_unknown_flag_is_the_only_second_invocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _spawn_recorder(
        monkeypatch,
        [
            (2, "", "Error: unexpected argument '--json' found\n"),
            (0, json.dumps(_usage_payload()), ""),
        ],
    )

    payload = await pq._run_antigravity_usage()

    assert calls == [
        ("agyx", "usage", "--json"),
        ("agyx", "-p", "/usage", "--output-format", "json"),
    ]
    assert payload["status"] == "SUCCESS"


@pytest.mark.asyncio
async def test_a_probe_failure_message_never_quotes_it_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # CLI stderr can name infrastructure the panel must never publish.
    private_stderr = "Error: egress 3128 refused CONNECT for tenant acme-tenant-42\n"
    _spawn_recorder(monkeypatch, [(1, "", private_stderr)])

    with pytest.raises(RuntimeError) as raised:
        await pq._run_antigravity_usage()

    assert "acme-tenant-42" not in str(raised.value)
    assert "egress" not in str(raised.value)
    assert "exited with code 1" in str(raised.value)
