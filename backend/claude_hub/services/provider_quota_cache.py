"""Persistent stale-while-revalidate store for provider quota readings.

The provider-specific reading (Codex rollout files, MASO HTTP, Cursor
ConnectRPC, the Antigravity CLI) lives in ``provider_quota``. This module owns
the other half of the problem: *when* to ask, and *what to show* while asking.

Three properties make the panel answer in one paint:

- every provider has its own reading, its own TTL and its own snapshot on disk,
  so one slow provider can never delay or discard another;
- a reading is served immediately and refreshed behind the request, and the
  response says ``refreshing`` when a newer one is on its way;
- probes are single-flight per provider, so concurrent panels and the warm-up
  chain share one CLI launch instead of stacking them.

Nothing here is a credential: a reading is percentages, reset times, a plan
name and a message. The snapshot directory is created owner-only anyway.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from ..models import ProviderQuota, QuotaResponse
from .runtime_isolation import resolve_runtime_home

logger = logging.getLogger(__name__)

_QUOTA_CACHE_TTL = 120.0
_QUOTA_HARD_STALE_TTL = 900.0
# A reading is a snapshot of a window that moves slowly, so the cost of a probe
# — not freshness — decides its lifetime. Antigravity pays a whole CLI start for
# an unchanged weekly figure; Cursor a ConnectRPC round trip.
_QUOTA_TTL_BY_PROVIDER: Dict[str, float] = {
    "codex": _QUOTA_CACHE_TTL,
    "maso": _QUOTA_CACHE_TTL,
    "cursor": 300.0,
    "antigravity": 300.0,
}
# A failed probe is retried sooner than a successful one, so a transient
# failure does not leave the panel wrong for a whole TTL. Antigravity retries
# slowest because each attempt costs a CLI start.
_QUOTA_RETRY_TTL_BY_PROVIDER: Dict[str, float] = {
    "codex": 60.0,
    "maso": 60.0,
    "cursor": 120.0,
    "antigravity": 180.0,
}
# How long an explicit refresh waits for the probe before answering with the
# cached reading plus ``refreshing``. Fast providers finish inside this; a slow
# CLI keeps running and lands on the next poll instead of holding the request.
_QUOTA_FORCED_WAIT_S = 3.0
# The one request that has nothing cached at all still waits this long, so a
# fast provider's first reading is in the very first paint. Measured on the
# development host: Codex, MASO and Cursor all answer inside 1.1s from cold.
_QUOTA_COLD_GRACE_S = 1.5
# A snapshot older than this is not worth reviving: the window it describes is
# long gone, and showing it would be worse than a cold first read.
_QUOTA_SNAPSHOT_MAX_AGE_S = 7 * 24 * 3600.0
# The warm-up timer chain stops after this long without anyone reading quota:
# keeping a panel's cache hot is worth a probe every few minutes while it is
# being looked at, not a CLI launch every five minutes for a whole idle night.
_QUOTA_IDLE_STOP_S = 15 * 60.0
_QUOTA_SNAPSHOT_DIR_ENV = "CLAUDE_HUB_QUOTA_SNAPSHOT_DIR"
_QUOTA_SNAPSHOT_MAGIC = "CHQUOTA01"
# Shown for a provider whose very first probe is still running: the panel is
# loading, not reporting an outage.
_QUOTA_FIRST_READ_MESSAGE = "Reading this provider's quota for the first time; the card updates as soon as the probe answers."

# Provider badge severity, shared with the readers so a retained or released
# reading is summarised exactly the way a live one is. "unknown" outranks
# "within" so a reading we could not fully confirm never looks like a clean bill
# of health.
STATE_SEVERITY = {"within": 0, "no_limit": 0, "no_data": 1, "unknown": 2, "near": 3, "over": 4}

QuotaProviderName = Literal["codex", "maso", "cursor", "antigravity"]
_QUOTA_PROVIDERS: Tuple[QuotaProviderName, ...] = ("codex", "maso", "cursor", "antigravity")

# Process-local readings, bounded to the four providers. Aggregate and
# single-provider requests share readings and work; a slow provider never
# delays another's cache. The value is ``(expires_at_monotonic, reading)``.
_QUOTA_CACHE: Dict[QuotaProviderName, Tuple[float, ProviderQuota]] = {}
# ``(forced, task)`` per provider: the single-flight slot that makes concurrent
# requests share one probe instead of stacking CLI processes.
_QUOTA_IN_FLIGHT: Dict[QuotaProviderName, Tuple[bool, asyncio.Task[ProviderQuota]]] = {}
# Pending one-shot timer that keeps a provider's reading warm after it expires,
# so the panel opens on a fresh snapshot instead of waiting for a probe.
_QUOTA_NEXT_REFRESH: Dict[QuotaProviderName, asyncio.TimerHandle] = {}
# Wall-clock time each cached reading was taken, so an age check still measures
# the real reading rather than the cache slot a restart rebuilt around it.
_QUOTA_SAVED_AT: Dict[QuotaProviderName, float] = {}
# Last time anything asked for this provider's quota. The warm-up chain stops
# once nobody has looked for a while instead of probing a closed panel forever.
_QUOTA_LAST_READ: Dict[QuotaProviderName, float] = {}


Probe = Callable[[bool], Awaitable[ProviderQuota]]

# How to reach each provider. Registered by ``provider_quota`` as lambdas that
# resolve its module globals at call time, so a test that replaces one reader
# is honoured by the cache without any re-registration.
_PROBES: Dict[str, Probe] = {}


def register_probes(probes: Mapping[str, Probe]) -> None:
    """Remember how to probe each provider for callers that have none (timers)."""
    _PROBES.clear()
    _PROBES.update(probes)


def _probe(provider: QuotaProviderName) -> Probe:
    try:
        return _PROBES[provider]
    except KeyError:  # pragma: no cover - registration happens at import
        raise RuntimeError(f"no quota probe registered for {provider}") from None


def _reset_epoch(value: Any) -> Optional[float]:
    """Parse a provider reset timestamp, or None when it is absent or garbled."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def worst_state(states: Sequence[str]) -> str:
    """Pick the provider badge from its limits, most severe first."""
    if not states:
        return "unknown"
    return max(states, key=lambda state: STATE_SEVERITY.get(state, 2))


def _release_expired_limits(reading: ProviderQuota, now: float) -> ProviderQuota:
    """Blank the percentages of any window whose reset has already passed.

    ``resets_at`` closes a rolling window: once it has passed, the percentage
    describes a window that no longer exists. A cached or persisted reading can
    outlive its own reset, so this runs whenever a reading is served from a
    snapshot and whenever one is retained across a failed probe.

    The provider summary has to follow the limits. A reading whose only window
    was ``over`` and has since reset is not an exhausted provider any more, and
    leaving ``state='over'`` behind would make routing treat it as one (see
    ``cross_reviewer_quota.is_candidate_quota_exhausted``'s provider-level
    fallback, which trusts ``state`` when no limit carries ``over``).
    """
    if not reading.limits:
        return reading
    limits = []
    changed = False
    for limit in reading.limits:
        reset = _reset_epoch(limit.resets_at)
        expired = reset is not None and reset <= now
        if expired and not limit.stale:
            changed = True
            limits.append(
                limit.model_copy(
                    update={
                        "state": "unknown",
                        "used_percent": None,
                        "remaining_percent": None,
                        "stale": True,
                    }
                )
            )
        else:
            limits.append(limit)
    if not changed:
        return reading
    updates: Dict[str, Any] = {"limits": limits}
    if reading.available and reading.state not in {"unavailable", "not_configured"}:
        live_states = [limit.state for limit in limits if not limit.stale]
        if not live_states:
            # Every window has rolled over: nothing current is left to report,
            # whatever the stored badge said before.
            updates["state"] = "unknown"
            updates["stale"] = True
            if reading.state == "over" and reading.message:
                updates["message"] = ""
        else:
            # Releasing a window may only ever relax the summary. A reader with
            # its own governing rules (Cursor ignores a team pool next to spend
            # headroom) already chose the stored state; re-summarising its raw
            # limits must not make the provider look worse than it did.
            candidate = worst_state(live_states)
            stored_severity = STATE_SEVERITY.get(reading.state, 2)
            if STATE_SEVERITY.get(candidate, 2) <= stored_severity:
                updates["state"] = candidate
                if reading.state == "over" and candidate != "over" and reading.message:
                    updates["message"] = ""
            # Deliberately no `stale` write here: a released window next to a
            # live one leaves this reading exactly as current as it was, so a
            # staleness already set by the cache TTL or a retained outage must
            # survive. Clearing it would hide the stale banner and let routing
            # ignore its own age guard.
    return reading.model_copy(update=updates)


def _retain_last_reading(reading: ProviderQuota, previous: ProviderQuota) -> ProviderQuota:
    """Preserve historical values on a transient outage, never their freshness."""
    if reading.state != "unavailable" or not previous.limits:
        return reading
    now = time.time()
    limits = _release_expired_limits(previous, now).limits
    return previous.model_copy(
        update={
            "available": False,
            "state": "unavailable",
            "stale": True,
            "limits": limits,
            "message": f"{reading.message} Showing the last successful reading.",
        }
    )


def _consume_quota_task_exception(task: asyncio.Task[ProviderQuota]) -> None:
    """Prevent unhandled-exception warnings on detached background quota refreshes."""
    if not task.cancelled():
        task.exception()


def _quota_ttl(provider: QuotaProviderName) -> float:
    return _QUOTA_TTL_BY_PROVIDER.get(provider, _QUOTA_CACHE_TTL)


def _quota_retry_ttl(provider: QuotaProviderName) -> float:
    return _QUOTA_RETRY_TTL_BY_PROVIDER.get(provider, _QUOTA_RETRY_TTL_BY_PROVIDER["codex"])


# -- Snapshot persistence --------------------------------------------------
#
# A restart used to be a cold start: no reading anywhere, so the panel waited
# on a live probe — up to ~15s for the Antigravity CLI. One small JSON file per
# provider keeps the last reading across restarts, so the first paint after a
# deploy is the same <20ms read as any other. Nothing here is a credential:
# ``ProviderQuota`` carries percentages, reset times and a message.


def _snapshot_dir() -> Optional[Path]:
    """Directory for provider snapshots, or None when this host cannot have one."""
    override = os.environ.get(_QUOTA_SNAPSHOT_DIR_ENV, "").strip()
    try:
        if override:
            path = Path(override).expanduser()
        else:
            path = resolve_runtime_home() / "cache" / "provider_quota"
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return path
    except (OSError, RuntimeError, ValueError):
        # A read-only or isolated runtime home must not break the panel.
        logger.debug("quota snapshots unavailable", exc_info=True)
        return None


def _snapshot_path(provider: QuotaProviderName) -> Optional[Path]:
    directory = _snapshot_dir()
    return None if directory is None else directory / f"{provider}.json"


def _load_snapshot(provider: QuotaProviderName) -> Optional[Tuple[float, ProviderQuota]]:
    """Read one provider's persisted reading as ``(expires_at_monotonic, reading)``.

    The expiry is rebuilt from the wall-clock save time, so a snapshot saved
    before a restart keeps the remaining part of its TTL and an old one is
    served stale immediately.
    """
    path = _snapshot_path(provider)
    if path is None:
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("magic") != _QUOTA_SNAPSHOT_MAGIC:
        return None
    saved_at = raw.get("saved_at")
    body = raw.get("reading")
    if isinstance(saved_at, bool) or not isinstance(saved_at, (int, float)):
        return None
    wall_now = time.time()
    age = wall_now - float(saved_at)
    if age > _QUOTA_SNAPSHOT_MAX_AGE_S or age < -60.0 or not isinstance(body, dict):
        return None
    try:
        reading = ProviderQuota.model_validate(body)
    except ValueError:
        return None
    if reading.provider != provider:
        return None
    # Nothing restored is a live reading. A refresh flag is about a running
    # task, which cannot survive a restart.
    reading = reading.model_copy(update={"refreshing": False})
    # Only a provider we failed to read is presented as stale: "not configured"
    # and "no data" are answers, and marking them stale would both arm a stale
    # banner and make routing treat a genuinely absent provider as one worth
    # trying (``cross_reviewer_quota.is_candidate_ineligible``).
    if reading.state == "unavailable":
        reading = reading.model_copy(update={"stale": True})
    reading = _release_expired_limits(reading, wall_now)
    _QUOTA_SAVED_AT[provider] = float(saved_at)
    monotonic_now = time.monotonic()
    if reading.state == "unavailable":
        # An outage is retried by the very next read: the whole point of a
        # snapshot is to skip a probe, never to postpone a recovery. The
        # deadline is already in the past so no "fresh enough" check can win.
        return (monotonic_now - 1.0, reading)
    return (monotonic_now + _quota_ttl(provider) - age, reading)


def _store_snapshot(provider: QuotaProviderName, reading: ProviderQuota) -> None:
    """Persist one reading atomically; a failure only costs the next cold start."""
    path = _snapshot_path(provider)
    if path is None:
        return
    payload = {
        "magic": _QUOTA_SNAPSHOT_MAGIC,
        "provider": provider,
        "saved_at": time.time(),
        "reading": reading.model_dump(mode="json"),
    }
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        # Another user on the host must not read this account's plan and spend.
        descriptor = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload))
        os.replace(tmp, path)
    except OSError:
        logger.debug("quota snapshot write failed for %s", provider, exc_info=True)
        try:
            tmp.unlink()
        except OSError:
            pass


def _peek_snapshot(
    provider: QuotaProviderName,
) -> Optional[Tuple[float, ProviderQuota]]:
    """The provider's cached reading, hydrating from disk, without noting a read."""
    cached = _QUOTA_CACHE.get(provider)
    if cached is not None:
        return cached
    restored = _load_snapshot(provider)
    if restored is not None:
        _QUOTA_CACHE[provider] = restored
    return restored


def _cached_snapshot(
    provider: QuotaProviderName,
) -> Optional[Tuple[float, ProviderQuota]]:
    """A snapshot read by a caller: also the activity that keeps warm-up alive."""
    _QUOTA_LAST_READ[provider] = time.monotonic()
    return _peek_snapshot(provider)


def _active_refresh_task(provider: QuotaProviderName) -> Optional[asyncio.Task[ProviderQuota]]:
    """The provider's live probe for *this* event loop, dropping a stranded one.

    A task outlives nothing: if the loop that owned it is gone (a test or a
    restarted worker), its slot is stale and must not be handed to a caller
    that would then wait forever on a task nothing will run.
    """
    active = _QUOTA_IN_FLIGHT.get(provider)
    if active is None:
        return None
    task = active[1]
    if task.done():
        return None
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if task.get_loop() is not running:
        _QUOTA_IN_FLIGHT.pop(provider, None)
        return None
    return task


def _is_refreshing(provider: QuotaProviderName) -> bool:
    return _active_refresh_task(provider) is not None


def _with_refresh_state(provider: QuotaProviderName, reading: ProviderQuota) -> ProviderQuota:
    """Attach whether a newer reading for this provider is on its way."""
    refreshing = _is_refreshing(provider)
    if reading.refreshing == refreshing:
        return reading
    return reading.model_copy(update={"refreshing": refreshing})


def _expired_as_stale(cached: Tuple[float, ProviderQuota], now: float) -> ProviderQuota:
    """Mark a snapshot past its TTL so the panel never presents it as current."""
    reading = cached[1]
    if now < cached[0]:
        return reading
    if not reading.stale and reading.state != "not_configured":
        reading = reading.model_copy(update={"stale": True})
    return _release_expired_limits(reading, time.time())


def cancel_pending_refreshes() -> List[asyncio.Task[ProviderQuota]]:
    """Drop every warm-up timer and cancel running probes (backend shutdown).

    Returns the tasks it cancelled: cancelling is not the same as finishing, and
    a probe owns a CLI subprocess whose kill/reap must complete before the
    event loop closes. The caller awaits what this returns.
    """
    for handle in _QUOTA_NEXT_REFRESH.values():
        handle.cancel()
    _QUOTA_NEXT_REFRESH.clear()
    cancelled: List[asyncio.Task[ProviderQuota]] = []
    for _forced, task in list(_QUOTA_IN_FLIGHT.values()):
        if not task.done():
            task.cancel()
            cancelled.append(task)
    _QUOTA_IN_FLIGHT.clear()
    return cancelled


def _first_read_placeholder(provider: QuotaProviderName) -> ProviderQuota:
    """Stand-in for a probe still running with no earlier reading to show."""
    return ProviderQuota(
        provider=provider,
        available=False,
        state="no_data",
        message=_QUOTA_FIRST_READ_MESSAGE,
        refreshing=True,
    )


def _schedule_next_refresh(provider: QuotaProviderName, reading: ProviderQuota) -> None:
    """Keep a provider warm: refresh it again when its reading would expire.

    One-shot timers chain into each other, so nothing long-lived has to be
    cancelled at shutdown and a process that never reads quota never probes.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    previous = _QUOTA_NEXT_REFRESH.pop(provider, None)
    if previous is not None:
        previous.cancel()
    if reading.state == "not_configured":
        # Nothing to keep warm: this provider has no sign-in on this host, and
        # installing one is followed by a read that probes again.
        return
    delay = _quota_ttl(provider) if reading.available else _quota_retry_ttl(provider)

    def _tick() -> None:
        _QUOTA_NEXT_REFRESH.pop(provider, None)
        last_read = _QUOTA_LAST_READ.get(provider)
        if last_read is None or time.monotonic() - last_read > _QUOTA_IDLE_STOP_S:
            # Nobody has looked at this panel for a while: a closed panel must
            # not keep launching a CLI. The next read restarts the chain.
            return
        _ensure_quota_refresh_task(provider)

    _QUOTA_NEXT_REFRESH[provider] = loop.call_later(delay, _tick)


async def _run_quota_probe(provider: QuotaProviderName, refresh: bool) -> ProviderQuota:
    """Probe one provider, publish the reading, and free its single-flight slot."""
    try:
        reading = await _probe(provider)(refresh)
        # Hydrate first: after a restart the only copy of the last success is
        # the snapshot, and a probe that fails must still retain it. Peek, not
        # read: a background probe is not somebody looking at the panel, and
        # counting it would keep the warm-up chain alive forever.
        previous = _peek_snapshot(provider)
        if previous is not None:
            reading = _retain_last_reading(reading, previous[1])
        ttl = _quota_ttl(provider) if reading.available else _quota_retry_ttl(provider)
        _QUOTA_CACHE[provider] = (time.monotonic() + ttl, reading)
        _QUOTA_SAVED_AT[provider] = time.time()
        _store_snapshot(provider, reading)
        _schedule_next_refresh(provider, reading)
        return reading
    finally:
        active = _QUOTA_IN_FLIGHT.get(provider)
        if active is not None and active[1] is asyncio.current_task():
            _QUOTA_IN_FLIGHT.pop(provider, None)


def _ensure_quota_refresh_task(
    provider: QuotaProviderName, refresh: bool = False
) -> Optional[asyncio.Task[ProviderQuota]]:
    """Return the active in-flight refresh task or start a detached one."""
    active = _active_refresh_task(provider)
    if active is not None:
        return active
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return None
    task = asyncio.create_task(_run_quota_probe(provider, refresh))
    task.add_done_callback(_consume_quota_task_exception)
    _QUOTA_IN_FLIGHT[provider] = (refresh, task)
    return task


async def _chain_forced_probe(
    provider: QuotaProviderName, passive: asyncio.Task[ProviderQuota]
) -> ProviderQuota:
    """Wait out a passive probe, then run the forced one it could not satisfy.

    Only MASO needs this: its passive query asks the server for a cached
    snapshot, so a caller demanding a fresh reading has to ask again afterwards.
    Sharing this task between forced callers keeps that to one extra query.
    """
    try:
        await asyncio.shield(passive)
    except asyncio.CancelledError:
        if not passive.cancelled():
            raise
    except Exception:
        pass
    return await _run_quota_probe(provider, True)


def _ensure_forced_refresh_task(
    provider: QuotaProviderName,
) -> Optional[asyncio.Task[ProviderQuota]]:
    """Single-flight slot for an explicit refresh, honouring the in-flight probe."""
    active = _active_refresh_task(provider)
    if active is not None:
        forced = _QUOTA_IN_FLIGHT.get(provider, (False, active))[0]
        if forced or provider != "maso":
            # Any forced caller can join a forced probe, and a provider whose
            # cached query is live already is the same query word for word.
            return active
        task = asyncio.create_task(_chain_forced_probe(provider, active))
        task.add_done_callback(_consume_quota_task_exception)
        _QUOTA_IN_FLIGHT[provider] = (True, task)
        return task
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return None
    task = asyncio.create_task(_run_quota_probe(provider, True))
    task.add_done_callback(_consume_quota_task_exception)
    _QUOTA_IN_FLIGHT[provider] = (True, task)
    return task


def snapshot_cached(*, trigger_refresh: bool = True) -> Dict[str, ProviderQuota]:
    """Return cached quota readings immediately without awaiting live probes.

    Expired readings are marked stale while a coalesced background refresh runs
    in ``_QUOTA_IN_FLIGHT``, sharing work with ``/api/quota`` and routing calls.
    The snapshots on disk make this the same fast answer right after a restart.
    """
    now = time.monotonic()
    snapshot: Dict[str, ProviderQuota] = {}
    for name in _QUOTA_PROVIDERS:
        cached = _cached_snapshot(name)
        expired = cached is None or now >= cached[0]
        if cached is not None:
            snapshot[name] = _with_refresh_state(name, _expired_as_stale(cached, now))
        if trigger_refresh and expired:
            _ensure_quota_refresh_task(name, refresh=False)
    return snapshot


async def read_best_effort(timeout: float) -> Dict[str, ProviderQuota]:
    """Return available quota readings within ``timeout`` without cancelling slow probes.

    Cached readings (including stale ones while refreshing in the background)
    return immediately; cold providers run independently so a slow CLI provider
    cannot block or discard fast providers' readings.
    """
    now = time.monotonic()
    result: Dict[str, ProviderQuota] = {}
    cold_tasks: Dict[asyncio.Task[ProviderQuota], QuotaProviderName] = {}

    for name in _QUOTA_PROVIDERS:
        cached = _cached_snapshot(name)
        if cached is not None and now < cached[0]:
            result[name] = _with_refresh_state(name, cached[1])
            continue
        task = _ensure_quota_refresh_task(name, refresh=False)
        if cached is not None:
            result[name] = _with_refresh_state(name, _expired_as_stale(cached, now))
            saved_at = _QUOTA_SAVED_AT.get(name)
            cache_age = (
                time.time() - saved_at
                if saved_at is not None
                else now - (cached[0] - _quota_ttl(name))
            )
            if cache_age > _QUOTA_HARD_STALE_TTL and task is not None:
                cold_tasks[task] = name
            continue
        if task is not None:
            cold_tasks[task] = name

    if cold_tasks and timeout > 0:
        done, _pending = await asyncio.wait(cold_tasks.keys(), timeout=timeout)
        for task in done:
            name = cold_tasks[task]
            if task.cancelled():
                continue
            try:
                result[name] = _with_refresh_state(name, task.result())
            except Exception:
                logger.debug("Best-effort quota read failed for %s", name, exc_info=True)
    return result


async def _read_swr(providers: Tuple[QuotaProviderName, ...]) -> QuotaResponse:
    """Answer from cache immediately and let stale providers refresh in the background."""
    now = time.monotonic()
    readings: Dict[QuotaProviderName, ProviderQuota] = {}
    cold: Dict[QuotaProviderName, asyncio.Task[ProviderQuota]] = {}
    scheduled = False

    for name in providers:
        cached = _cached_snapshot(name)
        if cached is not None:
            if now >= cached[0]:
                # Expired: serve it now, marked stale, and refresh behind the
                # request. This is the whole point of the cache.
                scheduled = _ensure_quota_refresh_task(name) is not None or scheduled
            readings[name] = _with_refresh_state(name, _expired_as_stale(cached, now))
            continue
        task = _ensure_quota_refresh_task(name)
        scheduled = scheduled or task is not None
        if task is not None:
            cold[name] = task

    if cold:
        # Nothing cached for these yet. A single bounded wait lets a fast
        # provider answer this very request; a slow one degrades to a
        # placeholder that the panel replaces when its probe lands.
        await asyncio.wait(cold.values(), timeout=_QUOTA_COLD_GRACE_S)
        for name, task in cold.items():
            if task.done() and not task.cancelled() and task.exception() is None:
                readings[name] = _with_refresh_state(name, task.result())
            else:
                readings[name] = _first_read_placeholder(name)
    elif scheduled:
        # Give the freshly started probes one scheduling slot so an immediate
        # second request already sees them in flight instead of stacking.
        await asyncio.sleep(0)

    return QuotaResponse(providers=[readings[name] for name in providers])


async def _read_forced(providers: Tuple[QuotaProviderName, ...]) -> QuotaResponse:
    """Start a real probe per provider and answer with whatever is ready in time."""
    tasks: Dict[QuotaProviderName, Optional[asyncio.Task[ProviderQuota]]] = {}
    for name in providers:
        cached = _cached_snapshot(name)
        tasks[name] = _ensure_forced_refresh_task(name)

    waitable = [task for task in tasks.values() if task is not None]
    if waitable:
        await asyncio.wait(waitable, timeout=_QUOTA_FORCED_WAIT_S)

    readings: Dict[QuotaProviderName, ProviderQuota] = {}
    for name in providers:
        task = tasks[name]
        if task is not None and task.done() and not task.cancelled() and task.exception() is None:
            readings[name] = _with_refresh_state(name, task.result())
            continue
        cached = _peek_snapshot(name)
        if cached is None:
            readings[name] = _first_read_placeholder(name)
        else:
            readings[name] = _with_refresh_state(name, _expired_as_stale(cached, time.monotonic()))
    return QuotaResponse(providers=[readings[name] for name in providers])


async def read_quota(refresh: bool, providers: Sequence[QuotaProviderName]) -> QuotaResponse:
    """Serve these providers from cache, or probe them when ``refresh`` is set.

    ``refresh`` asks for a real probe. It waits only briefly, because a slow
    provider must not turn into a slow request: the answer then carries
    ``refreshing=True`` and the probe's result arrives on the next poll.
    """
    wanted: Tuple[QuotaProviderName, ...] = tuple(providers)
    if refresh:
        return await _read_forced(wanted)
    return await _read_swr(wanted)
