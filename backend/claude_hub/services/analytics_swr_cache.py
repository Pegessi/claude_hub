"""Persistent Stale-While-Revalidate (SWR) snapshot cache and low-priority prewarm for analytics.

Stores compressed pre-serialized JSON snapshots under ``<runtime_home>/cache/analytics_swr/``
with atomic ``tmp -> os.replace`` updates, an L1 in-memory LRU mirror, single-flight
background revalidation, monotonic generation fencing for ``refresh=true``, and
low-priority ``nice -n 19`` background prewarming across ``today``, ``7d``, ``30d``, and ``all``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import struct
import time
import uuid
import weakref
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional, Sequence, Tuple

from .runtime_isolation import resolve_runtime_home, resolve_state_root
from .session_timing_bundle import compare_days_for_range
from .session_timing_worker import run_isolated_analytics_job
from .token_usage_helpers import (
    normalize_time_range,
    resolve_reference_today,
    resolve_usage_timezone,
)

logger = logging.getLogger(__name__)

_MAGIC = b"CHSWR01\n"
_MEM_MAX_ENTRIES = 96
TOKEN_USAGE_TTL_S = 120.0
TIMING_TTL_S = 180.0
STANDARD_RANGES: Tuple[str, ...] = ("7d", "today", "30d", "all")

_TOKEN_WINDOW_FIELDS: Tuple[str, ...] = (
    "totals",
    "main_totals",
    "child_totals",
    "total_chats",
    "total_tasks",
    "total_turns",
    "metered_turns",
    "unmetered_turns",
    "coverage",
    "by_provider",
    "by_model",
    "by_chat",
    "by_task",
    "child_agents",
)


@dataclass(frozen=True)
class SwrSnapshotEntry:
    body: bytes
    saved_at: float
    local_date: str


@dataclass
class _SwrLoopState:
    fg_tasks: Dict[str, asyncio.Task[Dict[str, bytes]]] = field(default_factory=dict)
    bg_tasks: Dict[str, asyncio.Task[Dict[str, bytes]]] = field(default_factory=dict)
    prewarm_tasks: Dict[str, asyncio.Task[None]] = field(default_factory=dict)
    prewarmed_scopes: set[str] = field(default_factory=set)
    write_gen: Dict[str, int] = field(default_factory=dict)


_MEM_CACHE: "OrderedDict[str, SwrSnapshotEntry]" = OrderedDict()
_LOOP_STATES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _SwrLoopState]" = (
    weakref.WeakKeyDictionary()
)


def _loop_state() -> _SwrLoopState:
    loop = asyncio.get_running_loop()
    st = _LOOP_STATES.get(loop)
    if st is None:
        st = _SwrLoopState()
        _LOOP_STATES[loop] = st
    return st


def swr_cache_enabled(*, as_of_date: Optional[str] = None) -> bool:
    """Return True when persistent SWR caching is active for the current runtime."""
    if as_of_date is not None:
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return (
            os.environ.get("CLAUDE_HUB_ENABLE_ANALYTICS_SWR") == "1"
            or os.environ.get("CLAUDE_HUB_FORCE_ISOLATED_WORKER") == "1"
        )
    return True


def swr_cache_dir() -> Path:
    return resolve_runtime_home() / "cache" / "analytics_swr"


def _scope_pair() -> Tuple[str, str]:
    return (str(resolve_runtime_home()), str(resolve_state_root()))


def make_swr_key(namespace: str, key_parts: Sequence[Any]) -> str:
    raw = json.dumps(
        [*_scope_pair(), namespace, list(key_parts)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    digest = hashlib.blake2s(raw.encode("utf-8"), digest_size=16).hexdigest()
    return f"{namespace}_v1_{digest}"


def _snapshot_path(cache_key: str) -> Path:
    return swr_cache_dir() / f"{cache_key}.swr"


def clear_memory_swr_cache() -> None:
    """Clear process-local L1 mirror (used in tests to simulate a cold backend restart)."""
    _MEM_CACHE.clear()


def _mem_get(cache_key: str) -> Optional[SwrSnapshotEntry]:
    ent = _MEM_CACHE.get(cache_key)
    if ent is not None:
        _MEM_CACHE.move_to_end(cache_key)
    return ent


def _mem_put(cache_key: str, entry: SwrSnapshotEntry) -> None:
    _MEM_CACHE[cache_key] = entry
    _MEM_CACHE.move_to_end(cache_key)
    while len(_MEM_CACHE) > _MEM_MAX_ENTRIES:
        _MEM_CACHE.popitem(last=False)


def _read_disk_snapshot_sync(cache_key: str) -> Optional[SwrSnapshotEntry]:
    path = _snapshot_path(cache_key)
    if not path.is_file():
        return None
    try:
        raw = path.read_bytes()
        if len(raw) < 12 or raw[:8] != _MAGIC:
            return None
        (meta_len,) = struct.unpack(">I", raw[8:12])
        meta_end = 12 + meta_len
        if meta_len <= 0 or meta_end >= len(raw):
            return None
        meta = json.loads(raw[12:meta_end].decode("utf-8"))
        body = zlib.decompress(raw[meta_end:])
        saved_at = float(meta["saved_at"])
        local_date = str(meta.get("local_date") or "")
        return SwrSnapshotEntry(body=body, saved_at=saved_at, local_date=local_date)
    except Exception:
        return None


def _write_disk_snapshot_sync(cache_key: str, entry: SwrSnapshotEntry) -> None:
    target = _snapshot_path(cache_key)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        meta_bytes = json.dumps(
            {"saved_at": entry.saved_at, "local_date": entry.local_date},
            separators=(",", ":"),
        ).encode("utf-8")
        zbody = zlib.compress(entry.body, level=1)
        frame = _MAGIC + struct.pack(">I", len(meta_bytes)) + meta_bytes + zbody
        tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_bytes(frame)
        os.replace(tmp, target)
    except OSError:
        logger.debug("Failed to persist analytics SWR snapshot %s", target, exc_info=True)


def _is_entry_stale(entry: SwrSnapshotEntry, *, ttl_s: float, local_date: str) -> bool:
    if entry.local_date != local_date:
        return True
    age = time.time() - entry.saved_at
    return age >= ttl_s or age < -60.0


def _read_snapshot_fast(cache_key: str) -> Optional[SwrSnapshotEntry]:
    hit = _mem_get(cache_key)
    if hit is not None:
        return hit
    disk_hit = _read_disk_snapshot_sync(cache_key)
    if disk_hit is not None:
        _mem_put(cache_key, disk_hit)
    return disk_hit


async def _persist_entries(
    entries: Dict[str, bytes],
    *,
    local_date: str,
    group_key: Optional[str] = None,
    captured_group_gen: Optional[int] = None,
    min_gen_by_key: Optional[Dict[str, int]] = None,
    is_force_refresh: bool = False,
) -> None:
    st = _loop_state()
    if (
        not is_force_refresh
        and group_key is not None
        and captured_group_gen is not None
        and st.write_gen.get(group_key, 0) > captured_group_gen
    ):
        return
    now_ts = time.time()
    to_write: list[Tuple[str, SwrSnapshotEntry]] = []
    for key, body in entries.items():
        cur_gen = st.write_gen.get(key, 0)
        if is_force_refresh:
            st.write_gen[key] = cur_gen + 1
        elif min_gen_by_key is not None and cur_gen > min_gen_by_key.get(key, 0):
            # A newer explicit refresh=true already committed; do not overwrite with older BG output.
            continue
        ent = SwrSnapshotEntry(body=body, saved_at=now_ts, local_date=local_date)
        _mem_put(key, ent)
        to_write.append((key, ent))
    if to_write:
        await asyncio.to_thread(_write_many_snapshots_sync, to_write)


def _write_many_snapshots_sync(items: Sequence[Tuple[str, SwrSnapshotEntry]]) -> None:
    for key, ent in items:
        _write_disk_snapshot_sync(key, ent)


def _consume_bg_exc(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    try:
        exc = task.exception()
        if exc is not None:
            logger.debug("Analytics SWR background task failed: %s", exc)
    except BaseException:
        pass


def _schedule_background_revalidation(
    group_key: str,
    *,
    local_date: str,
    compute_fn: Callable[[bool], Awaitable[Dict[str, bytes]]],
) -> None:
    st = _loop_state()
    if group_key in st.bg_tasks and not st.bg_tasks[group_key].done():
        return
    if group_key in st.fg_tasks and not st.fg_tasks[group_key].done():
        return
    captured_gens = dict(st.write_gen)
    captured_grp_gen = st.write_gen.get(group_key, 0)

    async def _runner() -> Dict[str, bytes]:
        try:
            entries = await compute_fn(False)
            await _persist_entries(
                entries,
                local_date=local_date,
                group_key=group_key,
                captured_group_gen=captured_grp_gen,
                min_gen_by_key=captured_gens,
                is_force_refresh=False,
            )
            return entries
        finally:
            if st.bg_tasks.get(group_key) is task:
                st.bg_tasks.pop(group_key, None)

    task = asyncio.create_task(_runner())
    task.add_done_callback(_consume_bg_exc)
    st.bg_tasks[group_key] = task


async def get_or_compute_swr(
    *,
    cache_key: str,
    group_key: str,
    ttl_s: float,
    local_date: str,
    refresh: bool,
    compute_fn: Callable[[bool], Awaitable[Dict[str, bytes]]],
    trigger_prewarm: bool = True,
) -> bytes:
    """Serve snapshot immediately (revalidating in background if stale) or block on refresh/cold miss."""
    st = _loop_state()
    if trigger_prewarm and os.environ.get("CLAUDE_HUB_DISABLE_SWR_PREWARM") != "1":
        ensure_analytics_swr_prewarm_scheduled()

    if not refresh:
        cached = _read_snapshot_fast(cache_key)
        if cached is not None:
            if _is_entry_stale(cached, ttl_s=ttl_s, local_date=local_date):
                _schedule_background_revalidation(
                    group_key, local_date=local_date, compute_fn=compute_fn
                )
            return cached.body

        # Cold miss: join any already-running background or foreground job for the same group
        bg = st.bg_tasks.get(group_key)
        if bg is not None and not bg.done() and not bg.cancelling():
            entries = await asyncio.shield(bg)
            if cache_key in entries:
                return entries[cache_key]

        fg = st.fg_tasks.get(group_key)
        if fg is None or fg.done() or fg.cancelling():
            captured_gens = dict(st.write_gen)
            captured_grp_gen = st.write_gen.get(group_key, 0)

            async def _cold_fill() -> Dict[str, bytes]:
                try:
                    computed = await compute_fn(False)
                    await _persist_entries(
                        computed,
                        local_date=local_date,
                        group_key=group_key,
                        captured_group_gen=captured_grp_gen,
                        min_gen_by_key=captured_gens,
                        is_force_refresh=False,
                    )
                    return computed
                finally:
                    if st.fg_tasks.get(group_key) is new_fg:
                        st.fg_tasks.pop(group_key, None)

            new_fg = asyncio.create_task(_cold_fill())
            new_fg.add_done_callback(_consume_bg_exc)
            st.fg_tasks[group_key] = new_fg
            fg = new_fg

        entries = await asyncio.shield(fg)
        if cache_key in entries:
            return entries[cache_key]

    # Explicit refresh=True (or non-standard key fallback): force blocking recomputation and fence older BG writes
    st.write_gen[group_key] = st.write_gen.get(group_key, 0) + 1
    st.write_gen[cache_key] = st.write_gen.get(cache_key, 0) + 1
    fresh_entries = await compute_fn(True)
    await _persist_entries(
        fresh_entries,
        local_date=local_date,
        group_key=group_key,
        is_force_refresh=True,
    )
    return fresh_entries[cache_key]


# ---------------------------------------------------------------------------
# Key builders & single-pass sibling projection for Token Usage & Timing
# ---------------------------------------------------------------------------


def token_usage_key_for_range(
    *,
    norm_range: str,
    workspace_id: Optional[str],
    chat_id: Optional[str],
    task_id: Optional[str],
    include_archived: bool,
    tz_label: str,
) -> str:
    return make_swr_key(
        "token_usage",
        (workspace_id, chat_id, task_id, include_archived, norm_range, tz_label),
    )


def token_usage_group_key(
    *,
    workspace_id: Optional[str],
    chat_id: Optional[str],
    task_id: Optional[str],
    include_archived: bool,
    tz_label: str,
) -> str:
    return make_swr_key(
        "token_usage_grp",
        (workspace_id, chat_id, task_id, include_archived, tz_label),
    )


def project_token_usage_siblings(
    raw_body: bytes,
    *,
    requested_range: str,
    workspace_id: Optional[str],
    chat_id: Optional[str],
    task_id: Optional[str],
    include_archived: bool,
    tz_label: str,
) -> Dict[str, bytes]:
    """Derive all 4 standard range snapshots (today, 7d, 30d, all) from a single TokenUsageResponse."""
    req_key = token_usage_key_for_range(
        norm_range=requested_range,
        workspace_id=workspace_id,
        chat_id=chat_id,
        task_id=task_id,
        include_archived=include_archived,
        tz_label=tz_label,
    )
    out: Dict[str, bytes] = {req_key: raw_body}
    try:
        doc = json.loads(raw_body.decode("utf-8"))
        windows = doc.get("windows")
        if not isinstance(windows, dict):
            return out
        series_7d = (
            windows["7d"].get("daily_series", [])
            if isinstance(windows.get("7d"), dict)
            else doc.get("daily_series", [])
        )
        for rng in STANDARD_RANGES:
            r_key = token_usage_key_for_range(
                norm_range=rng,
                workspace_id=workspace_id,
                chat_id=chat_id,
                task_id=task_id,
                include_archived=include_archived,
                tz_label=tz_label,
            )
            if rng == requested_range:
                out[r_key] = raw_body
                continue
            win = windows.get(rng)
            if not isinstance(win, dict):
                continue
            projected = dict(doc)
            projected["time_range"] = rng
            for fld in _TOKEN_WINDOW_FIELDS:
                if fld in win:
                    projected[fld] = win[fld]
            projected["daily_series"] = series_7d if rng == "today" else win.get("daily_series", [])
            out[r_key] = json.dumps(projected, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
    except Exception:
        pass
    return out


def _forensic_payload_version() -> str:
    """Version the forensic payload shape, so widened detectors never serve an old snapshot."""
    from .session_timing_rollup import FORENSIC_DISTILL_VERSION

    return FORENSIC_DISTILL_VERSION


def timing_bundle_key(
    *,
    norm_range: str,
    provider_norm: Optional[str],
    include_automated: bool,
    tz_label: str,
) -> str:
    return make_swr_key(
        "timing_bundle",
        (
            "json",
            norm_range,
            provider_norm,
            include_automated,
            tz_label,
            _forensic_payload_version(),
        ),
    )


def timing_overview_key(
    *,
    output_format: str,
    norm_range: str,
    workspace_id: Optional[str],
    provider_norm: Optional[str],
    origin_norm: Optional[str],
    include_archived: bool,
    include_automated: bool,
    idle_threshold_seconds: int,
    max_sessions: int,
    tz_label: str,
) -> str:
    return make_swr_key(
        "timing_overview",
        (
            output_format,
            norm_range,
            workspace_id,
            provider_norm,
            origin_norm,
            include_archived,
            include_automated,
            idle_threshold_seconds,
            max_sessions,
            tz_label,
        ),
    )


def timing_insights_key(
    *,
    output_format: str,
    norm_range: str,
    provider_norm: Optional[str],
    include_automated: bool,
    tz_label: str,
    start_date: Optional[str],
    end_date: Optional[str],
) -> str:
    return make_swr_key(
        "timing_insights",
        (
            output_format,
            norm_range,
            provider_norm,
            include_automated,
            tz_label,
            start_date,
            end_date,
            _forensic_payload_version(),
        ),
    )


def timing_compare_key(
    *,
    output_format: str,
    days: int,
    before_start: Optional[str],
    before_end: Optional[str],
    after_start: Optional[str],
    after_end: Optional[str],
    provider_norm: Optional[str],
    include_automated: bool,
    tz_label: str,
    min_turns_guardrail: int,
) -> str:
    return make_swr_key(
        "timing_compare",
        (
            output_format,
            days,
            before_start,
            before_end,
            after_start,
            after_end,
            provider_norm,
            include_automated,
            tz_label,
            min_turns_guardrail,
            # The comparison embeds forensic KPI deltas, so a widened forensic payload must not
            # serve a cached comparison computed from the previous shape.
            _forensic_payload_version(),
        ),
    )


def project_timing_bundle_siblings(
    bundle_body: bytes,
    *,
    norm_range: str,
    provider_norm: Optional[str],
    include_automated: bool,
    tz_label: str,
) -> Dict[str, bytes]:
    """Slice a single-pass TimingBundleReport JSON into bundle, overview, insights, and compare keys."""
    b_key = timing_bundle_key(
        norm_range=norm_range,
        provider_norm=provider_norm,
        include_automated=include_automated,
        tz_label=tz_label,
    )
    out: Dict[str, bytes] = {b_key: bundle_body}
    try:
        doc = json.loads(bundle_body.decode("utf-8"))
        if not isinstance(doc, dict):
            return out
        ov = doc.get("overview")
        ins = doc.get("insights")
        cmp_obj = doc.get("compare")
        if isinstance(ov, dict):
            ov_key = timing_overview_key(
                output_format="json",
                norm_range=norm_range,
                workspace_id=None,
                provider_norm=provider_norm,
                origin_norm=None,
                include_archived=True,
                include_automated=include_automated,
                idle_threshold_seconds=1800,
                max_sessions=200,
                tz_label=tz_label,
            )
            out[ov_key] = json.dumps(ov, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if isinstance(ins, dict):
            ins_key = timing_insights_key(
                output_format="json",
                norm_range=norm_range,
                provider_norm=provider_norm,
                include_automated=include_automated,
                tz_label=tz_label,
                start_date=None,
                end_date=None,
            )
            out[ins_key] = json.dumps(ins, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
        cmp_days = compare_days_for_range(norm_range)
        if cmp_days is not None and isinstance(cmp_obj, dict):
            cmp_key = timing_compare_key(
                output_format="json",
                days=cmp_days,
                before_start=None,
                before_end=None,
                after_start=None,
                after_end=None,
                provider_norm=provider_norm,
                include_automated=include_automated,
                tz_label=tz_label,
                min_turns_guardrail=20,
            )
            out[cmp_key] = json.dumps(cmp_obj, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
    except Exception:
        pass
    return out


# ---------------------------------------------------------------------------
# Low-priority background prewarm & lifecycle hooks
# ---------------------------------------------------------------------------


async def run_standard_token_usage_compute(
    *,
    norm_range: str,
    workspace_id: Optional[str] = None,
    chat_id: Optional[str] = None,
    task_id: Optional[str] = None,
    include_archived: bool = True,
    tz: Optional[str] = None,
    utc_offset_minutes: Optional[int] = None,
    tz_label: str,
    force_refresh: bool = False,
) -> Dict[str, bytes]:
    body = await run_isolated_analytics_job(
        "token_usage",
        {
            "workspace_id": workspace_id,
            "chat_id": chat_id,
            "task_id": task_id,
            "include_archived": include_archived,
            "time_range": norm_range,
            "tz": tz,
            "utc_offset_minutes": utc_offset_minutes,
            "as_of_date": None,
        },
        domain="token_usage",
        coalesce=not force_refresh,
        timeout_s=60.0,
    )
    return project_token_usage_siblings(
        body,
        requested_range=norm_range,
        workspace_id=workspace_id,
        chat_id=chat_id,
        task_id=task_id,
        include_archived=include_archived,
        tz_label=tz_label,
    )


async def run_standard_timing_bundle_compute(
    *,
    norm_range: str,
    provider: Optional[str] = None,
    provider_norm: Optional[str] = None,
    include_automated: bool = False,
    tz: Optional[str] = None,
    utc_offset_minutes: Optional[int] = None,
    tz_label: str,
    force_refresh: bool = False,
) -> Dict[str, bytes]:
    eff_range = normalize_time_range(norm_range)
    body = await run_isolated_analytics_job(
        "timing_bundle",
        {
            "time_range": eff_range,
            "provider": provider,
            "include_automated": include_automated,
            "tz": tz,
            "utc_offset_minutes": utc_offset_minutes,
            "as_of_date": None,
            "output_format": "json",
        },
        domain="timing",
        coalesce=not force_refresh,
        timeout_s=90.0,
    )
    return project_timing_bundle_siblings(
        body,
        norm_range=eff_range,
        provider_norm=provider_norm,
        include_automated=include_automated,
        tz_label=tz_label,
    )


async def prewarm_standard_analytics_windows(*, initial_delay_s: float = 0.0) -> None:
    """Sequentially warm Token Usage and Timing (7d/today/30d/all) in low-priority workers."""
    if not swr_cache_enabled():
        return
    if initial_delay_s > 0:
        await asyncio.sleep(initial_delay_s)

    target_tz, tz_label = resolve_usage_timezone(None, None)
    today_iso = resolve_reference_today(target_tz, None).isoformat()

    # 1. Warm token_usage (one single worker job warms all 4 standard ranges)
    tu_all_key = token_usage_key_for_range(
        norm_range="all",
        workspace_id=None,
        chat_id=None,
        task_id=None,
        include_archived=True,
        tz_label=tz_label,
    )
    tu_hit = _read_snapshot_fast(tu_all_key)
    if tu_hit is None or _is_entry_stale(tu_hit, ttl_s=TOKEN_USAGE_TTL_S, local_date=today_iso):
        tu_grp = token_usage_group_key(
            workspace_id=None,
            chat_id=None,
            task_id=None,
            include_archived=True,
            tz_label=tz_label,
        )
        try:
            await get_or_compute_swr(
                cache_key=tu_all_key,
                group_key=tu_grp,
                ttl_s=TOKEN_USAGE_TTL_S,
                local_date=today_iso,
                refresh=False,
                compute_fn=lambda force: run_standard_token_usage_compute(
                    norm_range="all",
                    tz_label=tz_label,
                    force_refresh=force,
                ),
                trigger_prewarm=False,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Token usage SWR prewarm skipped on error", exc_info=True)

    def _make_timing_compute(r: str) -> Callable[[bool], Awaitable[Dict[str, bytes]]]:
        return lambda force: run_standard_timing_bundle_compute(
            norm_range=r,
            tz_label=tz_label,
            force_refresh=force,
        )

    # 2. Warm timing bundles across standard windows (7d first, then today, 30d, all)
    for rng in STANDARD_RANGES:
        await asyncio.sleep(0.02)
        b_key = timing_bundle_key(
            norm_range=rng,
            provider_norm=None,
            include_automated=False,
            tz_label=tz_label,
        )
        b_hit = _read_snapshot_fast(b_key)
        if b_hit is not None and not _is_entry_stale(
            b_hit, ttl_s=TIMING_TTL_S, local_date=today_iso
        ):
            continue
        compute_cb = _make_timing_compute(rng)
        try:
            if b_hit is None:
                await get_or_compute_swr(
                    cache_key=b_key,
                    group_key=b_key,
                    ttl_s=TIMING_TTL_S,
                    local_date=today_iso,
                    refresh=False,
                    compute_fn=compute_cb,
                    trigger_prewarm=False,
                )
            else:
                _schedule_background_revalidation(
                    b_key,
                    local_date=today_iso,
                    compute_fn=compute_cb,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Timing bundle SWR prewarm (%s) skipped on error", rng, exc_info=True)


def schedule_analytics_swr_prewarm(*, initial_delay_s: float = 1.5) -> Optional[asyncio.Task[None]]:
    """Schedule background low-priority analytics SWR prewarm on the active event loop."""
    if not swr_cache_enabled() or os.environ.get("CLAUDE_HUB_DISABLE_SWR_PREWARM") == "1":
        return None
    try:
        st = _loop_state()
    except RuntimeError:
        return None
    scope_id = "|".join(_scope_pair())
    existing = st.prewarm_tasks.get(scope_id)
    if existing is not None and not existing.done():
        return existing
    st.prewarmed_scopes.add(scope_id)

    async def _run() -> None:
        try:
            await prewarm_standard_analytics_windows(initial_delay_s=initial_delay_s)
        finally:
            if st.prewarm_tasks.get(scope_id) is task:
                st.prewarm_tasks.pop(scope_id, None)

    task = asyncio.create_task(_run())
    task.add_done_callback(_consume_bg_exc)
    st.prewarm_tasks[scope_id] = task
    return task


def ensure_analytics_swr_prewarm_scheduled() -> None:
    """Ensure standard windows prewarm once per runtime scope."""
    if not swr_cache_enabled() or os.environ.get("CLAUDE_HUB_DISABLE_SWR_PREWARM") == "1":
        return
    try:
        st = _loop_state()
    except RuntimeError:
        return
    scope_id = "|".join(_scope_pair())
    if scope_id in st.prewarmed_scopes:
        return
    schedule_analytics_swr_prewarm(initial_delay_s=0.05)


async def shutdown_analytics_swr() -> None:
    """Cancel and drain any active SWR background revalidation and prewarm tasks."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    st = _LOOP_STATES.get(loop)
    if st is None:
        return
    pending = [
        *st.prewarm_tasks.values(),
        *st.bg_tasks.values(),
        *st.fg_tasks.values(),
    ]
    st.prewarm_tasks.clear()
    st.bg_tasks.clear()
    st.fg_tasks.clear()
    st.prewarmed_scopes.clear()
    for task in pending:
        if not task.done():
            task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
