"""Read-only remaining-quota readings for Codex, MASO, and Antigravity.

Three independent sources, one shared vocabulary. Codex publishes no API, so its
reading is salvaged from the newest ``token_count`` record in the local rollout
files it writes per turn; MASO owns its own quota accounting and is asked over
HTTP; Antigravity is queried via its built-in ``agyx -p /usage`` command. None
of these paths creates a chat session, mutates provider state, or decides
anything: this module only reports what each provider last said, plus why a
reading is missing. A provider that cannot be read degrades to an unavailable
reading with an actionable message; it never raises at the caller.
"""

from __future__ import annotations

import asyncio
import glob
import heapq
import json
import logging
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Mapping, Optional, Tuple

import httpx

from ..models import ProviderQuota, QuotaLimit, QuotaResponse
from .agent_stream.maso_http import (
    MasoServiceUnavailable,
    configured_maso_base_url,
    maso_endpoint_labels,
    pinned_deployment_labels,
)
from .maso_discovery import discover_maso_service, local_maso_registry_ports

logger = logging.getLogger(__name__)

# Provider-neutral state vocabulary shared with the UI. Only MASO reports
# "no_limit"/"no_data" per limit; "unavailable" and "not_configured" are
# provider-level states Hub derives and never accepts from upstream.
_LIMIT_STATES = frozenset({"within", "near", "over", "no_limit", "no_data", "unknown"})
# Provider badge severity. "unknown" outranks "within" so a reading we could
# not fully confirm is never presented as a clean bill of health.
_STATE_SEVERITY = {"within": 0, "no_limit": 0, "no_data": 1, "unknown": 2, "near": 3, "over": 4}

# Hub-defined thresholds. Codex reports a raw percentage and no state, so Hub
# derives one. MASO computes its own near/over and is never re-thresholded
# here, because its bands account for grants Hub cannot see.
CODEX_NEAR_PERCENT = 80
CODEX_OVER_PERCENT = 100

# Bounds for the rollout scan. Rate-limit records are written at the end of
# every turn, so the tail of a file is enough; roughly one file in five (an
# aborted session) carries none at all, hence the small cross-file fallback.
_CODEX_TAIL_BYTES = 64 * 1024
_CODEX_MAX_FILES_READ = 8
# Opening file tails is the expensive step and is already bounded above. Stat
# is cheap, so the scan stats every rollout and retains only the newest
# candidates by mtime; the scan budget is a runaway guard, never the rule that
# decides which file is newest.
_CODEX_MAX_CANDIDATES = 64
_CODEX_MAX_FILES_VISITED = 20000

# MASO already caches this reading for ~60s server-side; the Hub-side TTL only
# keeps a shared panel from re-running service discovery on every poll.
_QUOTA_CACHE_TTL = 30.0
_MASO_TIMEOUT_S = 3.0
# agyx performs auth/network initialization even for /usage; successful warm
# calls can exceed 10s. Independent provider requests keep this budget off the
# fast providers' critical path.
_ANTIGRAVITY_TIMEOUT_S = 30.0

_CODEX_NO_DATA_MESSAGE = (
    "No Codex rate-limit reading was found on this host. "
    "Run or resume a Codex session, then refresh."
)
_CODEX_UNREADABLE_MESSAGE = (
    "Codex session files could not be read on this host. "
    "Check the permissions on the Codex home directory, then refresh."
)
_MASO_UNAVAILABLE_MESSAGE = "MASO quota is unavailable. Check the MASO service, then refresh."
# Nothing is broken when MASO simply is not part of this deployment, so this
# text states a fact and asks for no repair.
_MASO_NOT_CONFIGURED_MESSAGE = (
    "No MASO service is configured for this Hub, so there is no MASO quota to report."
)
_ANTIGRAVITY_UNAVAILABLE_MESSAGE = "Antigravity quota is unavailable. Check the Antigravity CLI /usage command or proxy, then refresh."
_ANTIGRAVITY_TIMEOUT_MESSAGE = "Antigravity quota query timed out. The CLI or its upstream connection may be slow; try refreshing again."
_ANTIGRAVITY_NOT_CONFIGURED_MESSAGE = (
    "No Antigravity CLI is configured for this Hub, so there is no Antigravity quota to report."
)

QuotaProviderName = Literal["codex", "maso", "antigravity"]
_QUOTA_PROVIDERS: Tuple[QuotaProviderName, ...] = ("codex", "maso", "antigravity")

# Process-local, bounded to the three providers. Aggregate and single-provider
# requests share readings and work; a slow provider never delays another's cache.
_QUOTA_CACHE: Dict[QuotaProviderName, Tuple[float, ProviderQuota]] = {}
_QUOTA_IN_FLIGHT: Dict[QuotaProviderName, Tuple[bool, asyncio.Task[ProviderQuota]]] = {}


def _iso_utc(epoch: float) -> Optional[str]:
    """Render a Unix timestamp as an ISO-8601 UTC string."""
    try:
        return (
            datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat().replace("+00:00", "Z")
        )
    except (OverflowError, OSError, ValueError):
        return None


def _valid_iso(value: Any) -> Optional[str]:
    """Pass an upstream ISO-8601 string through once it is known to parse."""
    if not isinstance(value, str) or not value:
        return None
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value


def _percent(value: Any) -> Optional[int]:
    """Clamp a provider percentage to a whole 0..100, or None when absent."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        rounded = int(round(float(value)))
    except (OverflowError, ValueError):
        return None
    return max(0, min(100, rounded))


def _limit_state(value: Any) -> str:
    """Accept only the shared vocabulary; anything else is reported unknown."""
    return value if isinstance(value, str) and value in _LIMIT_STATES else "unknown"


def _worst_state(states: List[str]) -> str:
    """Pick the provider badge from its limits, most severe first."""
    if not states:
        return "unknown"
    return max(states, key=lambda state: _STATE_SEVERITY.get(state, 2))


# -- Codex -----------------------------------------------------------------


def _codex_home_dir() -> Path:
    """Codex CLI home directory (respects $CODEX_HOME if set)."""
    override = os.environ.get("CODEX_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".codex"


def _codex_rollout_files() -> List[str]:
    """Return the newest rollout paths, newest-first by mtime.

    Ordering must come from mtime, not the ``YYYY/MM/DD`` directory or the
    timestamp in the filename: resuming an old session appends today's records
    to a file filed under its original date.

    Every rollout under both roots is stat'ed and only the newest
    ``_CODEX_MAX_CANDIDATES`` are kept, so the first entry is the globally
    newest file regardless of the order the filesystem enumerates in. Each
    root gets its own ``_CODEX_MAX_FILES_VISITED`` allowance so a crowded
    ``sessions/`` can never hide ``archived_sessions/``. That allowance is a
    runaway guard for a pathological tree, not a correctness budget: if it
    ever trips, the newest file can fall outside the visited set and the
    reading degrades visibly to an older ``as_of`` instead of failing.
    """
    home = _codex_home_dir()
    # Min-heap over (mtime_ns, path): the smallest is the first to be evicted.
    newest: List[Tuple[int, str]] = []
    for root in (home / "sessions", home / "archived_sessions"):
        if not root.is_dir():
            continue
        visited = 0
        for path in glob.iglob(str(root / "**" / "rollout-*.jsonl"), recursive=True):
            if visited >= _CODEX_MAX_FILES_VISITED:
                break
            visited += 1
            try:
                entry = (os.stat(path).st_mtime_ns, path)
            except OSError:
                continue
            if len(newest) < _CODEX_MAX_CANDIDATES:
                heapq.heappush(newest, entry)
            else:
                heapq.heappushpop(newest, entry)
    return [path for _mtime, path in sorted(newest, reverse=True)]


def _codex_tail(path: str) -> List[str]:
    """Read the last ``_CODEX_TAIL_BYTES`` of a rollout as lines."""
    with open(path, "rb") as source:
        size = os.fstat(source.fileno()).st_size
        if size > _CODEX_TAIL_BYTES:
            source.seek(size - _CODEX_TAIL_BYTES)
        raw = source.read(_CODEX_TAIL_BYTES)
    # A mid-line seek leaves a partial first line; it simply fails to parse.
    return raw.decode("utf-8", "ignore").split("\n")


def _codex_reading(path: str) -> Optional[Tuple[Optional[str], Dict[str, Any]]]:
    """Return ``(record timestamp, rate_limits)`` from the newest record.

    The quoted key is required: the bare word appears in ordinary conversation
    text, and only a ``token_count`` event carries a real reading.
    """
    for line in reversed(_codex_tail(path)):
        if '"rate_limits"' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("type") != "event_msg":
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            continue
        rate_limits = payload.get("rate_limits")
        if isinstance(rate_limits, dict):
            return _valid_iso(record.get("timestamp")), rate_limits
    return None


def _codex_latest_reading() -> Optional[Tuple[Optional[str], Dict[str, Any]]]:
    """Find the newest usable reading, falling back across recent sessions."""
    reads = 0
    for path in _codex_rollout_files():
        if reads >= _CODEX_MAX_FILES_READ:
            break
        reads += 1
        try:
            reading = _codex_reading(path)
        except OSError:
            # A rotated or unreadable file is not a failure of the reading.
            continue
        if reading is not None:
            return reading
    return None


def _codex_scope(window_minutes: int) -> Tuple[str, str]:
    """Map a Codex rate-limit window to a stable scope id and display label."""
    if window_minutes == 300:
        return "5h", "5-hour limit"
    if window_minutes == 10080:
        return "weekly", "Weekly limit"
    return f"{window_minutes}m", f"{window_minutes}-minute limit"


def _codex_limit(window: Any, now: float) -> Optional[Tuple[QuotaLimit, bool]]:
    """Build one limit from a Codex window, flagging an elapsed reading.

    ``resets_at`` closes a rolling window: once it has passed, ``used_percent``
    describes a window that no longer exists (observed dropping from 50% to
    38% at a rollover), so the figure is withheld instead of shown as current.
    """
    if not isinstance(window, dict):
        return None
    minutes = window.get("window_minutes")
    if isinstance(minutes, bool) or not isinstance(minutes, int):
        return None
    scope, label = _codex_scope(minutes)
    resets_raw = window.get("resets_at")
    resets_epoch = (
        float(resets_raw)
        if isinstance(resets_raw, (int, float)) and not isinstance(resets_raw, bool)
        else None
    )
    expired = resets_epoch is not None and now > resets_epoch
    used = None if expired else _percent(window.get("used_percent"))
    if used is None:
        state = "unknown"
    elif used >= CODEX_OVER_PERCENT:
        state = "over"
    elif used >= CODEX_NEAR_PERCENT:
        state = "near"
    else:
        state = "within"
    return (
        QuotaLimit(
            scope=scope,
            label=label,
            state=state,
            used_percent=used,
            remaining_percent=None if used is None else 100 - used,
            resets_at=_iso_utc(resets_epoch) if resets_epoch is not None else None,
        ),
        expired,
    )


def _codex_no_data() -> ProviderQuota:
    return ProviderQuota(
        provider="codex",
        available=False,
        state="no_data",
        message=_CODEX_NO_DATA_MESSAGE,
    )


def read_codex_quota() -> ProviderQuota:
    """Read the newest Codex rate-limit record written to this host."""
    try:
        reading = _codex_latest_reading()
    except (OSError, RuntimeError):
        logger.warning("codex quota: cannot scan rollout files", exc_info=True)
        return ProviderQuota(
            provider="codex",
            available=False,
            state="unavailable",
            message=_CODEX_UNREADABLE_MESSAGE,
        )
    if reading is None:
        return _codex_no_data()
    as_of, rate_limits = reading
    now = time.time()
    limits: List[QuotaLimit] = []
    stale = False
    for key in ("primary", "secondary"):
        built = _codex_limit(rate_limits.get(key), now)
        if built is None:
            continue
        limit, expired = built
        limits.append(limit)
        stale = stale or expired
    if not limits:
        # A record with no parseable window is no reading at all; keeping
        # available=True here would promise the panel rows it cannot draw.
        return _codex_no_data()
    credits = rate_limits.get("credits")
    balance = credits.get("balance") if isinstance(credits, dict) else None
    plan = rate_limits.get("plan_type")
    return ProviderQuota(
        provider="codex",
        available=True,
        state=_worst_state([limit.state for limit in limits]),
        message="",
        as_of=as_of,
        stale=stale,
        limits=limits,
        plan=plan if isinstance(plan, str) and plan else None,
        # Unit and precision are undocumented and the formatting drifts, so the
        # upstream string is forwarded verbatim rather than reinterpreted.
        credit_balance=balance if isinstance(balance, str) and balance else None,
    )


# -- MASO ------------------------------------------------------------------


def _maso_unavailable(message: str) -> ProviderQuota:
    return ProviderQuota(
        provider="maso",
        available=False,
        state="unavailable",
        message=message,
    )


def _maso_not_configured() -> ProviderQuota:
    return ProviderQuota(
        provider="maso",
        available=False,
        state="not_configured",
        message=_MASO_NOT_CONFIGURED_MESSAGE,
    )


def _maso_absent_from_deployment() -> bool:
    """Whether nothing on this host claims a MASO service at all.

    A deployment that never installs MASO must not be told to repair it; a
    permanent alert there would devalue the real ones. Explicit configuration
    and a local registry entry are both evidence that MASO belongs here, so a
    failed read is then a genuine fault. The configuration test mirrors the
    condition ``discover_maso_service`` uses to take its explicit target path,
    so this classification cannot drift from what discovery actually did.
    """
    if configured_maso_base_url({}) or os.environ.get("MASO_PORT"):
        return False
    try:
        return not local_maso_registry_ports()
    except MasoServiceUnavailable:
        # A registry too large to read is still evidence of a MASO install.
        return False


# MASO enforces quota per upstream deployment, including ones its `/api/models`
# catalog does not name: Router pins a model to a deployment (`pinned_deployment_labels`
# holds the ones this catalog lags), and a deployed id nothing names keeps a row
# of its own. Naming it what it is beats printing a bare id as if it were a model
# name; the deployment itself stays in `scope` for the row's tooltip.
_UNLISTED_ENDPOINT_LABEL = "Unlisted endpoint · {}"


def _maso_endpoints(rows: Any) -> List[str]:
    """The endpoints MASO reported a quota row for."""
    if not isinstance(rows, list):
        return []
    return [
        row["model"]
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("model"), str) and row.get("model")
    ]


def _maso_unlisted_label(endpoint: str) -> str:
    """A short name for an unnamed endpoint: its trailing code, or the id.

    Endpoint ids are ``ep-<timestamp>-<code>``; the trailing code is what makes
    two of them different at a glance, and the full id stays in ``scope``. Two
    endpoints that share a code keep their full ids so their rows stay distinct.
    """
    tail = endpoint.rsplit("-", 1)[-1] if "-" in endpoint else endpoint
    return _UNLISTED_ENDPOINT_LABEL.format(tail)


def _maso_unlisted_labels(endpoints: Iterable[str]) -> Dict[str, str]:
    """Labels for the endpoints no catalog row names.

    The trailing code identifies an endpoint at a glance, but two endpoints may
    share one; those rows keep their full ids so they stay distinguishable.
    """
    tails = {endpoint: _maso_unlisted_label(endpoint) for endpoint in endpoints}
    shared = {label for label in tails.values() if list(tails.values()).count(label) > 1}
    return {endpoint: endpoint if label in shared else label for endpoint, label in tails.items()}


def _maso_limits(rows: Any, labels: Optional[Mapping[str, str]] = None) -> List[QuotaLimit]:
    """Map MASO's per-model rows, preferring its grant-adjusted figures.

    The row's ``model`` is an upstream deployment, so the label is the model
    name known for it — the catalog's (`example-model`), or the model Router pinned
    to it when the catalog predates that pin — and a deployment neither names is
    labelled as unlisted instead of posing as a model; ``scope`` keeps the
    deployment itself, which is what MASO enforces.
    """
    limits: List[QuotaLimit] = []
    if not isinstance(rows, list):
        return limits
    named = labels or {}
    unlisted = _maso_unlisted_labels(_maso_endpoints(rows))
    for row in rows:
        if not isinstance(row, dict):
            continue
        model = row.get("model")
        if not isinstance(model, str) or not model:
            continue
        # MASO has already applied grants and its own thresholds; an absent
        # effective figure means "no number", not "fall back to the raw one".
        used = _percent(row.get("effectiveUsedPercent", row.get("percentUsed")))
        limits.append(
            QuotaLimit(
                scope=model,
                label=named.get(model) or unlisted.get(model, model),
                state=_limit_state(row.get("effectiveState") or row.get("state")),
                used_percent=used,
                remaining_percent=None if used is None else 100 - used,
                resets_at=row.get("resetAt") if isinstance(row.get("resetAt"), str) else None,
            )
        )
    return limits


async def read_maso_quota(refresh: bool = False) -> ProviderQuota:
    """Ask the discovered local MASO service for its quota snapshot."""
    try:
        base_url, models, _default = await discover_maso_service({})
    except MasoServiceUnavailable as exc:
        if _maso_absent_from_deployment():
            return _maso_not_configured()
        # Discovery messages name the configuration fix and carry no upstream
        # payload, so they are safe to show as-is.
        return _maso_unavailable(str(exc))
    except (ValueError, OSError):
        return _maso_unavailable(_MASO_UNAVAILABLE_MESSAGE)
    # Discovery already fetched the catalog: each option names its upstream
    # endpoint (`description`) and the model a person selects (`label`). A
    # catalog that repeats an endpoint without a primary marker keeps the first
    # name rather than the last. `labels` starts from the deployments Router
    # pinned after this catalog was built and lets every catalog row override
    # them, so a reloaded catalog always wins over the stopgap.
    named: Dict[str, str] = {}
    for option in models:
        if option.description and option.label and option.description not in named:
            named[option.description] = option.label
    labels: Dict[str, str] = {**pinned_deployment_labels(), **named}
    try:
        async with httpx.AsyncClient(
            base_url=base_url, trust_env=False, timeout=_MASO_TIMEOUT_S
        ) as client:
            response = await client.get(
                "/api/llm-quota", params={"refresh": "true"} if refresh else None
            )
            response.raise_for_status()
            payload = response.json()
            # Options cover the usual case with no extra request. A quota
            # endpoint they do not cover means either a group whose rows
            # disagree about their endpoint (one option per group keeps only
            # one of them) or an endpoint MASO does not list at all, so ask the
            # raw catalog once before labelling anything unlisted.
            endpoints = _maso_endpoints(payload.get("models"))
            if any(endpoint not in named for endpoint in endpoints):
                named = {**named, **await maso_endpoint_labels(client)}
                labels = {**pinned_deployment_labels(), **named}
    except (httpx.HTTPError, TimeoutError, ValueError):
        # Upstream status text may quote request detail; report Hub's own.
        logger.warning("maso quota: request failed", exc_info=True)
        return _maso_unavailable(_MASO_UNAVAILABLE_MESSAGE)
    if not isinstance(payload, dict) or payload.get("state") == "unavailable":
        return _maso_unavailable(_MASO_UNAVAILABLE_MESSAGE)
    enforcing = payload.get("enforcing")
    fetched_at = payload.get("fetchedAt")
    return ProviderQuota(
        provider="maso",
        available=True,
        state=_limit_state(payload.get("state")),
        message="",
        as_of=(
            _iso_utc(fetched_at)
            if isinstance(fetched_at, (int, float)) and not isinstance(fetched_at, bool)
            else None
        ),
        stale=False,
        limits=_maso_limits(payload.get("models"), labels),
        enforcing=enforcing if isinstance(enforcing, bool) else None,
    )


# -- Antigravity -----------------------------------------------------------


def _antigravity_home_dir() -> Path:
    """Antigravity CLI state directory (respects $ANTIGRAVITY_HOME if set)."""
    override = os.environ.get("ANTIGRAVITY_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".gemini" / "antigravity-cli"


def _antigravity_oauth_token_path() -> Path:
    return _antigravity_home_dir() / "antigravity-oauth-token"


def _antigravity_absent_from_deployment() -> bool:
    """Whether no Antigravity CLI sign-in state exists on this host."""
    return not _antigravity_oauth_token_path().exists()


def _antigravity_unavailable(
    message: str = _ANTIGRAVITY_UNAVAILABLE_MESSAGE,
) -> ProviderQuota:
    return ProviderQuota(
        provider="antigravity",
        available=False,
        state="unavailable",
        message=message,
    )


def _antigravity_not_configured() -> ProviderQuota:
    return ProviderQuota(
        provider="antigravity",
        available=False,
        state="not_configured",
        message=_ANTIGRAVITY_NOT_CONFIGURED_MESSAGE,
    )


def _antigravity_window_label(group_name: str, bucket: Dict[str, Any], scope: str) -> str:
    window = bucket.get("window")
    bucket_name = bucket.get("name")
    if window == "5h":
        suffix = "5-hour limit"
    elif window == "weekly":
        suffix = "Weekly limit"
    elif isinstance(bucket_name, str) and bucket_name:
        suffix = bucket_name
    else:
        suffix = scope
    return f"{group_name} · {suffix}" if group_name else suffix


def _antigravity_limit(
    group_name: str, bucket: Any, now: float
) -> Optional[Tuple[QuotaLimit, bool]]:
    """Build one limit from an Antigravity ``/usage`` quota bucket."""
    if not isinstance(bucket, dict):
        return None
    raw_id = bucket.get("id")
    raw_window = bucket.get("window")
    raw_name = bucket.get("name")
    if isinstance(raw_id, str) and raw_id:
        scope = raw_id
    elif isinstance(raw_window, str) and raw_window:
        scope = f"{group_name}:{raw_window}" if group_name else raw_window
    elif isinstance(raw_name, str) and raw_name:
        scope = f"{group_name}:{raw_name}" if group_name else raw_name
    else:
        return None

    label = _antigravity_window_label(group_name, bucket, scope)
    resets_at = _valid_iso(bucket.get("reset_time"))
    resets_epoch: Optional[float] = None
    if resets_at is not None:
        try:
            resets_epoch = datetime.fromisoformat(resets_at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            resets_epoch = None
    expired = resets_epoch is not None and now > resets_epoch

    raw_fraction = bucket.get("remaining_fraction")
    if (
        not expired
        and isinstance(raw_fraction, (int, float))
        and not isinstance(raw_fraction, bool)
    ):
        remaining = _percent(float(raw_fraction) * 100.0)
    else:
        remaining = None
    used = None if remaining is None else 100 - remaining

    if not expired and bucket.get("disabled") is True:
        state = "over"
    elif used is None:
        state = "unknown"
    elif used >= CODEX_OVER_PERCENT:
        state = "over"
    elif used >= CODEX_NEAR_PERCENT:
        state = "near"
    else:
        state = "within"

    return (
        QuotaLimit(
            scope=scope,
            label=label,
            state=state,
            used_percent=used,
            remaining_percent=remaining,
            resets_at=resets_at,
        ),
        expired,
    )


async def _run_antigravity_usage() -> Dict[str, Any]:
    """Run ``agyx -p /usage --output-format json`` and return the parsed payload."""
    proc = await asyncio.create_subprocess_exec(
        "agyx",
        "-p",
        "/usage",
        "--output-format",
        "json",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=_ANTIGRAVITY_TIMEOUT_S)
    except (asyncio.CancelledError, Exception):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        # Reap the task-owned CLI even when its caller disappears. Preserve
        # TimeoutError so the panel never mistakes a slow query for lost login.
        await proc.communicate()
        raise
    if proc.returncode != 0:
        raise RuntimeError(f"antigravity usage exited with code {proc.returncode}")
    payload = json.loads(stdout.decode("utf-8", errors="replace"))
    if not isinstance(payload, dict):
        raise ValueError("antigravity usage output is not a JSON object")
    return payload


async def read_antigravity_quota(refresh: bool = False) -> ProviderQuota:
    """Ask the local Antigravity CLI for its ``/usage`` quota snapshot."""
    del refresh
    if _antigravity_absent_from_deployment():
        return _antigravity_not_configured()
    if shutil.which("agyx") is None:
        return _antigravity_unavailable()
    try:
        payload = await _run_antigravity_usage()
    except TimeoutError:
        logger.warning("antigravity quota: command timed out after %.1fs", _ANTIGRAVITY_TIMEOUT_S)
        return _antigravity_unavailable(_ANTIGRAVITY_TIMEOUT_MESSAGE)
    except (OSError, RuntimeError, ValueError):
        logger.warning("antigravity quota: command failed", exc_info=True)
        return _antigravity_unavailable()
    if payload.get("status") != "SUCCESS":
        return _antigravity_unavailable()
    command = payload.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return _antigravity_unavailable()
    now = time.time()
    limits: List[QuotaLimit] = []
    stale = False
    for group in groups:
        if not isinstance(group, dict):
            continue
        raw_group_name = group.get("name")
        group_name = raw_group_name.strip() if isinstance(raw_group_name, str) else ""
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            built = _antigravity_limit(group_name, bucket, now)
            if built is None:
                continue
            limit, expired = built
            limits.append(limit)
            stale = stale or expired
    if not limits:
        return _antigravity_unavailable()
    return ProviderQuota(
        provider="antigravity",
        available=True,
        state=_worst_state([limit.state for limit in limits]),
        message="",
        as_of=_iso_utc(now),
        stale=stale,
        limits=limits,
    )


# -- Combined reading ------------------------------------------------------


async def _safe_read_maso_quota(refresh: bool) -> ProviderQuota:
    try:
        return await read_maso_quota(refresh=refresh)
    except Exception:
        logger.exception("maso quota: unexpected read failure")
        return _maso_unavailable(_MASO_UNAVAILABLE_MESSAGE)


async def _safe_read_antigravity_quota(refresh: bool) -> ProviderQuota:
    try:
        return await read_antigravity_quota(refresh=refresh)
    except Exception:
        logger.exception("antigravity quota: unexpected read failure")
        return _antigravity_unavailable(_ANTIGRAVITY_UNAVAILABLE_MESSAGE)


async def _safe_read_codex_quota() -> ProviderQuota:
    try:
        # Filesystem traversal must not block the event loop serving MASO/agyx.
        return await asyncio.to_thread(read_codex_quota)
    except Exception:
        logger.exception("codex quota: unexpected read failure")
        return ProviderQuota(
            provider="codex",
            available=False,
            state="unavailable",
            message=_CODEX_UNREADABLE_MESSAGE,
        )


def _retain_last_reading(reading: ProviderQuota, previous: ProviderQuota) -> ProviderQuota:
    """Preserve historical values on a transient outage, never their freshness."""
    if reading.state != "unavailable" or not previous.limits:
        return reading
    limits = []
    now = datetime.now(timezone.utc).timestamp()
    for limit in previous.limits:
        reset = _valid_iso(limit.resets_at)
        expired = (
            reset is not None
            and datetime.fromisoformat(reset.replace("Z", "+00:00")).timestamp() <= now
        )
        limits.append(
            limit.model_copy(
                update={"state": "unknown", "used_percent": None, "remaining_percent": None}
            )
            if expired
            else limit
        )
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


def _ensure_quota_refresh_task(
    provider: QuotaProviderName, refresh: bool = False
) -> Optional[asyncio.Task[ProviderQuota]]:
    """Return the active in-flight refresh task or start a detached one."""
    active = _QUOTA_IN_FLIGHT.get(provider)
    if active is not None and not active[1].done():
        return active[1]
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return None
    task = asyncio.create_task(_fetch_and_cache_quota(provider, refresh))
    task.add_done_callback(_consume_quota_task_exception)
    _QUOTA_IN_FLIGHT[provider] = (refresh, task)
    return task


async def _fetch_and_cache_quota(provider: QuotaProviderName, refresh: bool) -> ProviderQuota:
    try:
        if provider == "codex":
            reading = await _safe_read_codex_quota()
        elif provider == "maso":
            reading = await _safe_read_maso_quota(refresh)
        else:
            reading = await _safe_read_antigravity_quota(refresh)
        previous = _QUOTA_CACHE.get(provider)
        if previous is not None:
            reading = _retain_last_reading(reading, previous[1])
        _QUOTA_CACHE[provider] = (time.monotonic() + _QUOTA_CACHE_TTL, reading)
        return reading
    finally:
        active = _QUOTA_IN_FLIGHT.get(provider)
        if active is not None and active[1] is asyncio.current_task():
            _QUOTA_IN_FLIGHT.pop(provider, None)


async def _read_one_provider(provider: QuotaProviderName, refresh: bool) -> ProviderQuota:
    cached = _QUOTA_CACHE.get(provider)
    if not refresh and cached is not None and time.monotonic() < cached[0]:
        return cached[1]

    while (active := _QUOTA_IN_FLIGHT.get(provider)) is not None:
        forced, task = active
        # A disconnected panel must not cancel another panel's shared query.
        reading = await asyncio.shield(task)
        if not refresh or forced or provider != "maso":
            return reading
        # MASO's cached query cannot satisfy a force-refresh. Wait for it, then
        # coalesce forced callers into one fresh query instead of overlapping.

    task = asyncio.create_task(_fetch_and_cache_quota(provider, refresh))
    task.add_done_callback(_consume_quota_task_exception)
    _QUOTA_IN_FLIGHT[provider] = (refresh, task)
    return await asyncio.shield(task)


def snapshot_cached_provider_quota(*, trigger_refresh: bool = True) -> Dict[str, ProviderQuota]:
    """Return cached quota readings immediately without awaiting live probes.

    Expired readings are marked stale while a coalesced background refresh runs
    in ``_QUOTA_IN_FLIGHT``, sharing work with ``/api/quota`` and routing calls.
    """
    now = time.monotonic()
    snapshot: Dict[str, ProviderQuota] = {}
    for name in _QUOTA_PROVIDERS:
        cached = _QUOTA_CACHE.get(name)
        expired = cached is None or now >= cached[0]
        if cached is not None:
            reading = cached[1]
            if expired and not reading.stale:
                reading = reading.model_copy(update={"stale": True})
            snapshot[name] = reading
        if trigger_refresh and expired:
            _ensure_quota_refresh_task(name, refresh=False)
    return snapshot


async def read_provider_quota_best_effort(timeout: float) -> Dict[str, ProviderQuota]:
    """Return available quota readings within ``timeout`` without cancelling slow probes.

    Cached readings (including stale ones while refreshing in the background)
    return immediately; cold providers run independently so a slow CLI provider
    cannot block or discard fast providers' readings.
    """
    now = time.monotonic()
    result: Dict[str, ProviderQuota] = {}
    cold_tasks: Dict[asyncio.Task[ProviderQuota], QuotaProviderName] = {}

    for name in _QUOTA_PROVIDERS:
        cached = _QUOTA_CACHE.get(name)
        if cached is not None and now < cached[0]:
            result[name] = cached[1]
            continue
        task = _ensure_quota_refresh_task(name, refresh=False)
        if cached is not None:
            reading = cached[1]
            result[name] = reading if reading.stale else reading.model_copy(update={"stale": True})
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
                result[name] = task.result()
            except Exception:
                logger.debug("Best-effort quota read failed for %s", name, exc_info=True)
    return result


async def read_provider_quota(
    refresh: bool = False, provider: Optional[QuotaProviderName] = None
) -> QuotaResponse:
    """Read one provider independently, or all providers for existing CLI clients."""
    providers = (provider,) if provider is not None else _QUOTA_PROVIDERS
    readings = await asyncio.gather(*(_read_one_provider(name, refresh) for name in providers))
    return QuotaResponse(providers=list(readings))
