"""Helper dataclasses and pure aggregation utilities for token-usage accounting."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from ..models.agent_stream import normalize_provider_usage
from ..models.schema_domains import token_usage as _tu

_SEM_PROMPT = "Input includes cached prompt tokens; effective total = uncached input + output."
_PROVIDER_SEMANTICS: Dict[str, str] = {
    "codex": _SEM_PROMPT,
    "traex": _SEM_PROMPT,
    "claude": "Input includes uncached + cache read + cache write tokens; effective total = uncached input + output.",
    "maso": "Per-call LLM usage from MASO (prompt, cached, cache_write, completion, reasoning) including child sub-agents.",
    "antigravity": "Per-step usage summed across turn steps; input includes cache reads.",
    "cursor": "Reported when Cursor CLI/transcript includes token counters; ACP turns without counters are marked partial/unavailable.",
}
_MODEL_ENV_KEYS = (
    "CLAUDE_MODEL ANTHROPIC_MODEL CODEX_MODEL TRAEX_MODEL MASO_MODEL CURSOR_MODEL ANTIGRAVITY_MODEL MODEL"
).split()
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
_LOCAL_TZ: tzinfo = datetime.now().astimezone().tzinfo or timezone.utc
_COUNTER_FIELDS = (
    "input uncached_input cached cache_write output reasoning total gross_total".split()
)
_REV_END_KEYS = (
    "reviewed_at review_completed_at completed_at human_acceptance_requested_at review_skipped_at"
).split()
_WORK_END_KEYS = (
    "completed_at human_acceptance_requested_at review_completed_at reviewed_at review_skipped_at failed_at manual_aborted_at updated_at"
).split()
_VALID_TIME_RANGES: Tuple[_tu.TokenUsageTimeRange, ...] = ("today", "7d", "30d", "all")


def normalize_time_range(value: Optional[str]) -> _tu.TokenUsageTimeRange:
    if not isinstance(value, str):
        return "all"
    cleaned = value.strip().lower()
    if cleaned in ("today", "1d", "24h"):
        return "today"
    if cleaned in ("7d", "7days", "week"):
        return "7d"
    if cleaned in ("30d", "30days", "month"):
        return "30d"
    return "all"


def resolve_usage_timezone(
    tz_name: Optional[str] = None, utc_offset_minutes: Optional[int] = None
) -> Tuple[tzinfo, str]:
    if isinstance(tz_name, str) and tz_name.strip():
        candidate = tz_name.strip()
        try:
            return ZoneInfo(candidate), candidate
        except Exception:
            pass
    if isinstance(utc_offset_minutes, int) and not isinstance(utc_offset_minutes, bool):
        clamped = max(-840, min(840, utc_offset_minutes))
        sign = "+" if clamped >= 0 else "-"
        abs_m = abs(clamped)
        label = f"UTC{sign}{abs_m // 60:02d}:{abs_m % 60:02d}"
        return timezone(timedelta(minutes=clamped)), label
    now_local = datetime.now().astimezone()
    offset = now_local.utcoffset()
    if offset == timedelta(hours=8):
        return _LOCAL_TZ, "Asia/Shanghai"
    tz_label = str(now_local.tzname() or "UTC")
    return _LOCAL_TZ, tz_label


def resolve_reference_today(target_tz: tzinfo, as_of_date: Optional[str] = None) -> date:
    if isinstance(as_of_date, str) and as_of_date.strip():
        try:
            return date.fromisoformat(as_of_date.strip()[:10])
        except ValueError:
            pass
    return datetime.now(timezone.utc).astimezone(target_tz).date()


@dataclass
class _CountersAccum:
    input: int = 0
    uncached_input: int = 0
    cached: int = 0
    cache_write: int = 0
    output: int = 0
    reasoning: int = 0
    total: int = 0
    gross_total: int = 0

    def add_dict(self, raw: Optional[Dict[str, Any]], *, source: Optional[str] = None) -> None:
        if not isinstance(raw, dict):
            return
        g = lambda k: max(0, int(raw.get(k, 0) or 0))
        raw_inp, cached, cwrite = g("input"), g("cached"), g("cache_write")
        out, reas, tot = g("output"), g("reasoning"), g("total")
        raw_unc = raw.get("uncached_input")
        if cached > raw_inp:
            uncached, inp = raw_inp, raw_inp + cached + cwrite
        elif isinstance(raw_unc, int) and not isinstance(raw_unc, bool):
            uncached, inp = max(0, int(raw_unc)), max(raw_inp, max(0, int(raw_unc)) + cached)
        else:
            inp, uncached = raw_inp, max(0, raw_inp - cached)
        eff = (uncached + out) if (inp or out or cached) else tot
        grs = (inp + out) if (inp or out or cached) else tot
        for k, v in zip(_COUNTER_FIELDS, (inp, uncached, cached, cwrite, out, reas, eff, grs)):
            setattr(self, k, getattr(self, k) + v)

    def add_accum(self, other: "_CountersAccum") -> None:
        for k in _COUNTER_FIELDS:
            setattr(self, k, getattr(self, k) + getattr(other, k))

    def subtract_accum(self, other: "_CountersAccum") -> "_CountersAccum":
        d = lambda k: max(0, getattr(self, k) - getattr(other, k))
        inp, uncached, cached = d("input"), d("uncached_input"), d("cached")
        cwrite, out, reas = d("cache_write"), d("output"), d("reasoning")
        if inp < cached + uncached:
            inp = cached + uncached
        tot = uncached + out if (inp or out or cached) else max(0, self.total - other.total)
        gross = (
            inp + out if (inp or out or cached) else max(0, self.gross_total - other.gross_total)
        )
        return _CountersAccum(inp, uncached, cached, cwrite, out, reas, tot, gross)

    def is_nonzero(self) -> bool:
        return any(getattr(self, k) > 0 for k in _COUNTER_FIELDS)

    def to_model(self) -> _tu.TokenCounters:
        return _tu.TokenCounters(**self.__dict__)


def _sum_acc(*items: _CountersAccum) -> _CountersAccum:
    acc = _CountersAccum()
    for it in items:
        acc.add_accum(it)
    return acc


def _coverage_for_counts(turns: int, metered_turns: int) -> _tu.TokenUsageCoverageState:
    if turns <= 0:
        return "no_turns"
    if metered_turns <= 0:
        return "unavailable"
    return "partial" if metered_turns < turns else "complete"


def _coverage_note(
    provider: str, turns: int, metered: int, unmetered: int, *, supplemented_from_maso: bool = False
) -> str:
    if supplemented_from_maso and metered > 0 and metered >= turns:
        return "Session totals supplemented from MASO service token accounting."
    if turns <= 0:
        return "No completed turns recorded yet."
    if metered <= 0:
        sfx = " (Cursor ACP does not emit token usage)." if provider == "cursor" else "."
        return f"All {turns} turn(s) completed without provider-reported token counters{sfx}"
    if unmetered > 0:
        return (
            f"{metered} of {turns} turn(s) metered; {unmetered} turn(s) lack provider usage data."
        )
    return f"All {turns} completed turn(s) metered."


def _mk_child(*a: Any, **kw: Any) -> _tu.ChildAgentUsageItem:
    iid, kind, label, prov, mod, turns, m_turns, acc = a
    d: Dict[str, Any] = dict(id=iid, kind=kind, label=label, provider=prov, model=mod)
    d.update(turns=turns, metered_turns=m_turns, unmetered_turns=max(0, turns - m_turns))
    d.update(coverage=_coverage_for_counts(turns, m_turns), usage=acc.to_model(), **kw)
    return _tu.ChildAgentUsageItem(**d)


@dataclass
class _TurnUsageRecord:
    turn_id: Optional[str]
    sequence: int
    created_at: Optional[str]
    status: str
    provider: str
    model: Optional[str]
    metered: bool
    main_usage: _CountersAccum = field(default_factory=_CountersAccum)
    child_usage: _CountersAccum = field(default_factory=_CountersAccum)
    children_by_thread: Dict[str, Tuple[_CountersAccum, Optional[str]]] = field(
        default_factory=dict
    )
    by_model: Dict[str, Tuple[_CountersAccum, _CountersAccum]] = field(default_factory=dict)
    child_message_ids: Dict[str, Set[str]] = field(default_factory=dict)


@dataclass
class _StreamUsageData:
    stream_name: str
    session_id: str
    turns: List[_TurnUsageRecord] = field(default_factory=list)
    last_created_at: Optional[str] = None


class _ModelBucket:
    def __init__(self, model: str, provider: str) -> None:
        self.model = model
        self.provider = provider
        self.turns = 0
        self.child_calls = 0
        self.main_usage = _CountersAccum()
        self.child_usage = _CountersAccum()

    def add(
        self,
        main_part: _CountersAccum,
        child_part: _CountersAccum,
        *,
        is_turn: bool = True,
        child_call_count: int = 0,
    ) -> None:
        if is_turn and (main_part.is_nonzero() or child_part.is_nonzero()):
            self.turns += 1
        self.child_calls += child_call_count
        self.main_usage.add_accum(main_part)
        self.child_usage.add_accum(child_part)

    def to_model(self) -> _tu.ModelTokenUsage:
        u = _sum_acc(self.main_usage, self.child_usage).to_model()
        m, c = self.main_usage.to_model(), self.child_usage.to_model()
        d: Dict[str, Any] = dict(model=self.model, provider=self.provider, turns=self.turns)
        return _tu.ModelTokenUsage(
            **d, child_calls=self.child_calls, usage=u, main_usage=m, child_usage=c
        )


def _sort_models(buckets: Dict[Tuple[str, str], _ModelBucket]) -> List[_tu.ModelTokenUsage]:
    k = lambda m: (m.usage.gross_total, m.usage.total, m.turns)
    return sorted((b.to_model() for b in buckets.values()), key=k, reverse=True)


def _parse_env_model(env_source: Any) -> Optional[str]:
    env_d: Dict[str, str] = {}
    if isinstance(env_source, dict):
        env_d = {
            k.strip(): v.strip()
            for k, v in env_source.items()
            if isinstance(k, str) and isinstance(v, str)
        }
    elif isinstance(env_source, str):
        for m in (_ENV_LINE_RE.match(ln) for ln in env_source.splitlines()):
            if m:
                k, v = m.group(1), m.group(2).strip()
                env_d[k] = v[1:-1] if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"') else v
    return next(
        (env_d[k] for k in _MODEL_ENV_KEYS if env_d.get(k) and env_d[k] != "[REDACTED]"), None
    )


def _parse_turn_completed_event(raw_ev: Dict[str, Any]) -> Optional[_TurnUsageRecord]:
    if not isinstance(raw_ev, dict) or raw_ev.get("type") != "turn_completed":
        return None
    raw_pl = raw_ev.get("payload")
    payload: Dict[str, Any] = raw_pl if isinstance(raw_pl, dict) else {}
    t_id = raw_ev.get("turn_id")
    turn_id_str = t_id if isinstance(t_id, str) and t_id else None
    seq, c_at = int(raw_ev.get("stream_sequence") or 0), raw_ev.get("created_at")
    created_at_str = str(c_at) if c_at is not None else None
    status, provider = str(payload.get("status") or "completed"), str(
        raw_ev.get("agent_type") or "unknown"
    )
    p_mod = payload.get("model")
    default_model = p_mod.strip() if isinstance(p_mod, str) and p_mod.strip() else None
    usage_raw = payload.get("usage")
    if not isinstance(usage_raw, dict):
        return _TurnUsageRecord(
            turn_id_str, seq, created_at_str, status, provider, default_model, False
        )

    u_mod = usage_raw.get("model")
    default_model = u_mod.strip() if isinstance(u_mod, str) and u_mod.strip() else default_model
    main_accum = _CountersAccum()
    main_accum.add_dict(
        usage_raw["main"] if isinstance(usage_raw.get("main"), dict) else usage_raw, source=provider
    )

    child_accum = _CountersAccum()
    children_by_thread: Dict[str, Tuple[_CountersAccum, Optional[str]]] = {}
    child_message_ids: Dict[str, Set[str]] = {}
    children_raw = usage_raw.get("children")
    children_mod: Optional[str] = None
    if isinstance(children_raw, dict):
        cm_raw = children_raw.get("model")
        if isinstance(cm_raw, str) and cm_raw.strip():
            children_mod = cm_raw.strip()
        by_th = children_raw.get("by_thread")
        if isinstance(by_th, dict) and by_th:
            for tid, t_u in by_th.items():
                if isinstance(tid, str) and tid and isinstance(t_u, dict):
                    t_acc = _CountersAccum()
                    t_acc.add_dict(t_u, source=provider)
                    if t_acc.is_nonzero():
                        tm = t_u.get("model")
                        children_by_thread[tid] = (
                            t_acc,
                            tm.strip() if isinstance(tm, str) and tm.strip() else children_mod,
                        )
                        child_accum.add_accum(t_acc)
                        raw_mids = t_u.get("message_ids")
                        if isinstance(raw_mids, list):
                            mset = {str(x) for x in raw_mids if isinstance(x, str) and x}
                            if mset:
                                child_message_ids[tid] = mset
        else:
            child_accum.add_dict(children_raw, source=provider)

    by_model: Dict[str, Tuple[_CountersAccum, _CountersAccum]] = {}
    by_m_raw = usage_raw.get("by_model")
    if isinstance(by_m_raw, dict) and by_m_raw:
        c_m_bucks: Dict[str, _CountersAccum] = {}
        for _, (c_acc, c_mod) in children_by_thread.items():
            if c_mod or default_model:
                c_m_bucks.setdefault(str(c_mod or default_model), _CountersAccum()).add_accum(c_acc)
        if not children_by_thread and child_accum.is_nonzero() and (children_mod or default_model):
            c_m_bucks.setdefault(str(children_mod or default_model), _CountersAccum()).add_accum(
                child_accum
            )
        for m_name, m_u in by_m_raw.items():
            if isinstance(m_name, str) and m_name.strip() and isinstance(m_u, dict):
                tot_m = _CountersAccum()
                tot_m.add_dict(m_u, source=provider)
                if tot_m.is_nonzero():
                    cp = c_m_bucks.pop(m_name.strip(), _CountersAccum())
                    by_model[m_name.strip()] = (tot_m.subtract_accum(cp), cp)
        for mc, cp in c_m_bucks.items():
            if cp.is_nonzero():
                by_model[mc] = (_CountersAccum(), cp)
    else:
        if main_accum.is_nonzero() and default_model:
            by_model[default_model] = (_sum_acc(main_accum), _CountersAccum())
        if children_by_thread:
            for _, (c_acc, c_mod) in children_by_thread.items():
                em = c_mod or children_mod or default_model
                if em and c_acc.is_nonzero():
                    mp, cp = by_model.get(em, (_CountersAccum(), _CountersAccum()))
                    cp.add_accum(c_acc)
                    by_model[em] = (mp, cp)
        elif child_accum.is_nonzero() and (children_mod or default_model):
            em = str(children_mod or default_model)
            mp, cp = by_model.get(em, (_CountersAccum(), _CountersAccum()))
            cp.add_accum(child_accum)
            by_model[em] = (mp, cp)

    metered = main_accum.is_nonzero() or child_accum.is_nonzero()
    args = (turn_id_str, seq, created_at_str, status, provider, default_model, metered)
    return _TurnUsageRecord(
        *args, main_accum, child_accum, children_by_thread, by_model, child_message_ids
    )


def _dedupe_turn_records(records: Iterable[_TurnUsageRecord]) -> List[_TurnUsageRecord]:
    by_tid: Dict[str, _TurnUsageRecord] = {}
    unkeyed: List[_TurnUsageRecord] = []
    for rec in records:
        if rec.turn_id is None:
            unkeyed.append(rec)
            continue
        ex = by_tid.get(rec.turn_id)
        if (
            ex is None
            or (rec.metered and not ex.metered)
            or (rec.metered == ex.metered and rec.sequence >= ex.sequence)
        ):
            by_tid[rec.turn_id] = rec
    return sorted([*by_tid.values(), *unkeyed], key=lambda item: item.sequence)


def _session_id_from_stream_name(stream_name: str) -> str:
    fn = stream_name.rsplit("/", 1)[-1]
    return next((fn[: -len(s)] for s in (".events.jsonl", ".jsonl") if fn.endswith(s)), fn)


@lru_cache(maxsize=65536)
def _parse_iso_dt_cached(raw: str) -> Optional[datetime]:
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return (
        dt.replace(tzinfo=_LOCAL_TZ).astimezone(timezone.utc)
        if dt.tzinfo is None
        else dt.astimezone(timezone.utc)
    )


def _parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    return _parse_iso_dt_cached(value.strip())


@lru_cache(maxsize=65536)
def _iso_to_local_date(raw: str, target_tz: tzinfo) -> Optional[date]:
    dt = _parse_iso_dt_cached(raw)
    return dt.astimezone(target_tz).date() if dt is not None else None


def _turn_local_date(turn: _TurnUsageRecord, target_tz: tzinfo) -> Optional[date]:
    if not isinstance(turn.created_at, str) or not turn.created_at.strip():
        return None
    return _iso_to_local_date(turn.created_at.strip(), target_tz)


def _session_backfill_date(
    maso_tot_dict: Dict[str, Any],
    turns: List[_TurnUsageRecord],
    target_tz: tzinfo,
) -> Optional[date]:
    """Return a date for MASO session backfill only when explicitly timestamped on a 0-turn session.

    Cumulative MASO ``/api/token-usage`` ``by_session`` counters are lifetime lump sums without
    per-turn or per-day timestamps. When a session has recorded turns (or no explicit single-day
    timestamp on the MASO reading itself), the residual delta is unallocated (``None``) so adding
    a new metered turn today never migrates historical lump-sum backfill into Today or daily buckets.
    """
    if turns:
        return None
    for ts_key in ("date", "day", "timestamp", "updated_at"):
        raw_ts = maso_tot_dict.get(ts_key)
        if isinstance(raw_ts, str) and raw_ts.strip():
            dt = _parse_iso_dt(raw_ts)
            if dt is not None:
                return dt.astimezone(target_tz).date()
    return None


def _task_end_dt(
    task: Dict[str, Any], *, role: str = "worker", next_start_dt: Optional[datetime] = None
) -> Optional[datetime]:
    st = str(task.get("status") or "")
    if role == "reviewer":
        keys = (*_REV_END_KEYS, "updated_at") if st not in ("working", "queued") else _REV_END_KEYS
        raw_end = next((task.get(k) for k in keys if task.get(k)), None)
    elif st in ("working", "queued") and not task.get("completed_at"):
        raw_end = None
    else:
        raw_end = next((task.get(k) for k in _WORK_END_KEYS if task.get(k)), None)
    end_dt = _parse_iso_dt(str(raw_end) if raw_end else None)
    return (min(end_dt, next_start_dt) if end_dt else next_start_dt) if next_start_dt else end_dt


def _turn_matches_task(
    turn: _TurnUsageRecord,
    task: Dict[str, Any],
    *,
    session_task_count: int,
    role: str,
    next_start_dt: Optional[datetime] = None,
) -> bool:
    task_id, tid = str(task.get("id") or ""), turn.turn_id or ""
    if not task_id:
        return False
    if task_id in tid:
        return True
    er_tid = (
        task["execution_ref"].get("turn_id")
        if isinstance(task.get("execution_ref"), dict)
        else None
    )
    if isinstance(er_tid, str) and er_tid and tid == er_tid:
        return True
    if session_task_count == 1 and role in ("worker", "reviewer"):
        return True
    turn_dt = _parse_iso_dt(turn.created_at)
    start_dt = _parse_iso_dt(task.get("started_at") or task.get("created_at"))
    end_dt = _task_end_dt(task, role=role, next_start_dt=next_start_dt)
    if turn_dt is not None and start_dt is not None:
        is_open = str(task.get("status") or "") in ("working", "queued")
        return (
            (start_dt <= turn_dt <= end_dt)
            if end_dt is not None
            else (is_open and turn_dt >= start_dt)
        )
    return False


def _resolve_workspace_display_name(
    ws_id: str, ws_doc: Dict[str, Any], tabs_ws_names: Dict[str, str]
) -> str:
    raw_ws = ws_doc.get("workspace")
    ws_info: Dict[str, Any] = raw_ws if isinstance(raw_ws, dict) else {}
    name = ws_info.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    if ws_id in tabs_ws_names:
        return tabs_ws_names[ws_id]
    raw_sess = ws_doc.get("sessions")
    s_paths = [
        s.get("workspace_path") or s.get("remote_cwd")
        for s in (raw_sess if isinstance(raw_sess, list) else [])
        if isinstance(s, dict)
    ]
    for p in [
        ws_info.get("path") or ws_info.get("root_path") or ws_info.get("remote_cwd"),
        *s_paths,
    ]:
        if isinstance(p, str) and p.strip():
            base = Path(p.strip().rstrip("/")).name
            if base:
                return base
    return ws_id[:8]


@dataclass
class _DailyBucketAccum:
    day: date
    turns: int = 0
    metered_turns: int = 0
    unmetered_turns: int = 0
    main_usage: _CountersAccum = field(default_factory=_CountersAccum)
    child_usage: _CountersAccum = field(default_factory=_CountersAccum)
    chat_ids: Set[str] = field(default_factory=set)
    task_ids: Set[str] = field(default_factory=set)
    model_buckets: Dict[Tuple[str, str], _ModelBucket] = field(default_factory=dict)

    def to_point(self) -> _tu.DailyTokenUsagePoint:
        tot = _sum_acc(self.main_usage, self.child_usage).to_model()
        sorted_mods = _sort_models(self.model_buckets)
        top_mod = sorted_mods[0].model if sorted_mods else None
        iso_d = self.day.isoformat()
        return _tu.DailyTokenUsagePoint(
            date=iso_d,
            label=iso_d[5:],
            turns=self.turns,
            metered_turns=self.metered_turns,
            unmetered_turns=self.unmetered_turns,
            chats=len(self.chat_ids),
            tasks=len(self.task_ids),
            models=len(sorted_mods),
            top_model=top_mod,
            usage=tot,
            main_usage=self.main_usage.to_model(),
            child_usage=self.child_usage.to_model(),
            by_model=sorted_mods,
        )


def build_daily_series_for_range(
    day_map: Dict[date, _DailyBucketAccum],
    time_range: _tu.TokenUsageTimeRange,
    today_date: date,
) -> List[_tu.DailyTokenUsagePoint]:
    if time_range == "today":
        dates = [today_date]
    elif time_range == "7d":
        dates = [today_date - timedelta(days=offset) for offset in range(6, -1, -1)]
    elif time_range == "30d":
        dates = [today_date - timedelta(days=offset) for offset in range(29, -1, -1)]
    else:
        base_7d = {today_date - timedelta(days=offset) for offset in range(6, -1, -1)}
        if not day_map:
            dates = sorted(base_7d)
        else:
            earliest = min(min(day_map.keys()), today_date - timedelta(days=6))
            latest = max(max(day_map.keys()), today_date)
            if (latest - earliest).days <= 60:
                span = (latest - earliest).days
                dates = [earliest + timedelta(days=idx) for idx in range(span + 1)]
            else:
                recent_30d = {today_date - timedelta(days=offset) for offset in range(29, -1, -1)}
                dates = sorted(set(day_map.keys()) | recent_30d | base_7d)
    return [
        (day_map[d].to_point() if d in day_map else _DailyBucketAccum(d).to_point()) for d in dates
    ]


def _scale_accum(acc: _CountersAccum, ratio: float) -> _CountersAccum:
    if ratio <= 0:
        return _CountersAccum()
    if ratio >= 1.0:
        return _sum_acc(acc)
    inp = int(round(acc.input * ratio))
    cached = min(inp, int(round(acc.cached * ratio)))
    uncached = max(0, inp - cached)
    cwrite = int(round(acc.cache_write * ratio))
    out = int(round(acc.output * ratio))
    reas = int(round(acc.reasoning * ratio))
    tot = uncached + out if (inp or out or cached) else int(round(acc.total * ratio))
    gross = inp + out if (inp or out or cached) else int(round(acc.gross_total * ratio))
    return _CountersAccum(inp, uncached, cached, cwrite, out, reas, tot, gross)


def _distribute_to_turns(
    turns: List[_TurnUsageRecord],
    idxs: List[int],
    delta_acc: _CountersAccum,
    provider: str,
    fallback_model: str,
    *,
    add_to_existing: bool = False,
    weights: Optional[List[int]] = None,
) -> List[_TurnUsageRecord]:
    new_turns = list(turns)
    n_t = len(idxs)
    tot_w = float(sum(weights)) if weights else float(n_t)
    rem = delta_acc
    for pos_i, t_idx in enumerate(idxs):
        ratio = (weights[pos_i] / tot_w) if weights else (1.0 / n_t)
        part = rem if pos_i == n_t - 1 else _scale_accum(delta_acc, ratio)
        rem = rem.subtract_accum(part)
        old_tr = new_turns[t_idx]
        t_mod = old_tr.model or fallback_model
        if add_to_existing:
            new_main = _sum_acc(old_tr.main_usage, part)
            new_by_m = dict(old_tr.by_model)
            mp, cp = new_by_m.get(t_mod, (_CountersAccum(), _CountersAccum()))
            new_by_m[t_mod] = (_sum_acc(mp, part), cp)
            c_u, c_th, c_mids = (
                old_tr.child_usage,
                old_tr.children_by_thread,
                old_tr.child_message_ids,
            )
        else:
            new_main = part
            new_by_m = {t_mod: (_sum_acc(part), _CountersAccum())}
            c_u, c_th, c_mids = _CountersAccum(), {}, {}
        new_turns[t_idx] = _TurnUsageRecord(
            turn_id=old_tr.turn_id,
            sequence=old_tr.sequence,
            created_at=old_tr.created_at,
            status=old_tr.status,
            provider=provider,
            model=t_mod,
            metered=True,
            main_usage=new_main,
            child_usage=c_u,
            children_by_thread=c_th,
            by_model=new_by_m,
            child_message_ids=c_mids,
        )
    return new_turns


def _clone_claude_turn(
    ct: _TurnUsageRecord,
    *,
    turn_id: Optional[str] = None,
    sequence: Optional[int] = None,
    created_at: Optional[str] = None,
    status: str = "completed",
    model: Optional[str] = None,
) -> _TurnUsageRecord:
    return _TurnUsageRecord(
        turn_id=turn_id if turn_id is not None else ct.turn_id,
        sequence=sequence if sequence is not None else ct.sequence,
        created_at=created_at if created_at is not None else ct.created_at,
        status=status,
        provider="claude",
        model=model or ct.model,
        metered=True,
        main_usage=_sum_acc(ct.main_usage),
        child_usage=_sum_acc(ct.child_usage),
        children_by_thread=dict(ct.children_by_thread),
        by_model={k: (_sum_acc(v[0]), _sum_acc(v[1])) for k, v in ct.by_model.items()},
        child_message_ids={k: set(v) for k, v in ct.child_message_ids.items()},
    )


def recover_retired_workspace_sessions(
    session_meta: Dict[str, Dict[str, Any]],
    ws_states: Dict[str, Dict[str, Any]],
    streams_by_session: Dict[str, _StreamUsageData],
    tabs_ws_names: Dict[str, str],
) -> None:
    """Register retired workspace worker/reviewer sessions still present in streams or tasks."""
    task_session_roles: Dict[str, Tuple[str, str, Optional[str]]] = {}
    for w_key, ws_doc in ws_states.items():
        raw_tasks = ws_doc.get("tasks")
        t_list: List[Any] = raw_tasks if isinstance(raw_tasks, list) else []
        for t in t_list:
            if not isinstance(t, dict):
                continue
            ca = str(t.get("started_at") or t.get("created_at") or "") or None
            w_sid = t.get("session_id")
            if isinstance(w_sid, str) and w_sid and w_sid not in session_meta:
                task_session_roles.setdefault(w_sid, (w_key, "worker", ca))
            r_sid = t.get("review_session_id")
            if isinstance(r_sid, str) and r_sid and r_sid not in session_meta:
                task_session_roles[r_sid] = (w_key, "reviewer", ca)

    for sid, sd in streams_by_session.items():
        if sid in session_meta or not sd.turns:
            continue
        resolved_ws_id: Optional[str] = None
        parts = sd.stream_name.split("/")
        if len(parts) >= 4 and parts[0] == "workspaces" and parts[2] == "agent_streams":
            resolved_ws_id = parts[1]
        role = "worker"
        ca = sd.turns[0].created_at
        if sid in task_session_roles:
            t_ws, role, t_ca = task_session_roles[sid]
            resolved_ws_id = resolved_ws_id or t_ws
            ca = ca or t_ca
        elif any((tr.turn_id or "").startswith("review:") for tr in sd.turns):
            role = "reviewer"
        if not resolved_ws_id:
            continue
        ws_doc = ws_states.get(resolved_ws_id, {})
        ws_name = _resolve_workspace_display_name(resolved_ws_id, ws_doc, tabs_ws_names)
        prov = next((tr.provider for tr in sd.turns if tr.provider != "unknown"), "unknown")
        if prov == "terminal":
            continue
        mod = next((tr.model for tr in sd.turns if tr.model), None)
        session_meta[sid] = {
            "chat_id": sid,
            "session_id": sid,
            "title": sid,
            "provider": prov,
            "model": mod,
            "surface": "workspace_session",
            "role": role,
            "workspace_id": resolved_ws_id,
            "workspace_name": ws_name,
            "archived": True,
            "parent_chat_id": None,
            "agent_session_id": None,
            "created_at": ca,
        }


def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    res, shift = 0, 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        res |= (b & 0x7F) << shift
        if not (b & 0x80):
            return res, pos
        shift += 7
    return res, pos


def _parse_cursor_root_blob(buf: bytes) -> Tuple[int, List[str]]:
    pos, n = 0, len(buf)
    used_tok = 0
    turn_ids: List[str] = []
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        if tag == 0:
            break
        fn, wt = tag >> 3, tag & 0x7
        if wt == 0:
            _, pos = _read_varint(buf, pos)
        elif wt == 1:
            pos += 8
        elif wt == 2:
            length, pos = _read_varint(buf, pos)
            if fn == 8 and length == 32:
                turn_ids.append(buf[pos : pos + length].hex())
            elif fn == 5 and length > 0:
                spos, send = pos, min(n, pos + length)
                while spos < send:
                    stag, spos = _read_varint(buf, spos)
                    sfn, swt = stag >> 3, stag & 0x7
                    if swt == 0:
                        sval, spos = _read_varint(buf, spos)
                        if sfn == 1:
                            used_tok = sval
                            break
                    elif swt == 2:
                        slen, spos = _read_varint(buf, spos)
                        spos += slen
                    else:
                        break
            pos += length
        elif wt == 5:
            pos += 4
        else:
            break
    return used_tok, turn_ids


def _extract_cursor_root_used_tokens(db_p: Path) -> int:
    used_tok = 0
    try:
        conn = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True, timeout=0.5)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key='0'").fetchone()
            if row and row[0]:
                meta_obj = json.loads(bytes.fromhex(str(row[0])).decode("utf-8"))
                rid = meta_obj.get("latestRootBlobId")
                if isinstance(rid, str) and rid:
                    brow = conn.execute("SELECT data FROM blobs WHERE id=?", (rid,)).fetchone()
                    if brow and brow[0]:
                        used_tok, _ = _parse_cursor_root_blob(bytes(brow[0]))
        finally:
            conn.close()
    except Exception:
        return 0
    return used_tok


_TAB_ID_RE = re.compile(r"CLAUDE_HUB_TAB_ID=([0-9a-fA-F-]{36})")
_REPORT_SID_RE = re.compile(r"claude-hub session report ([A-Za-z0-9_-]+)")
_UPDATED_AT_RE = re.compile(r'"updated_at"\s*:\s*([0-9.]+)')
_CREATED_AT_RE = re.compile(r'"created_at"\s*:\s*([0-9.]+)')
_MODEL_STR_RE = re.compile(r'"model"\s*:\s*"([^"]+)"')
_MASO_INDEX_HEADER_CACHE: Dict[
    str, Tuple[int, int, Optional[str], Optional[str], Optional[float], Optional[str]]
] = {}


def _read_maso_index_header(
    agent_sid: str,
) -> Tuple[Optional[str], Optional[str], Optional[float], Optional[str]]:
    idx_p = Path.home() / ".maso" / "sessions" / agent_sid / "index.json"
    if not idx_p.is_file():
        return None, None, None, None
    try:
        st = idx_p.stat()
        mtime_ns, sz = st.st_mtime_ns, st.st_size
    except OSError:
        return None, None, None, None
    cache_key = f"{idx_p}:{agent_sid}"
    cached = _MASO_INDEX_HEADER_CACHE.get(cache_key)
    if cached is not None and cached[0] == mtime_ns and cached[1] == sz:
        return cached[2], cached[3], cached[4], cached[5]
    tid: Optional[str] = None
    sid: Optional[str] = None
    ts_val: Optional[float] = st.st_mtime
    mod: Optional[str] = None
    try:
        with idx_p.open("rb") as f:
            head = f.read(16384).decode("utf-8", errors="replace")
            m_tab = _TAB_ID_RE.search(head)
            if m_tab:
                tid = m_tab.group(1)
            m_sess = _REPORT_SID_RE.search(head)
            if m_sess:
                sid = m_sess.group(1)
            m_up = _UPDATED_AT_RE.search(head[:256]) or _CREATED_AT_RE.search(head[:256])
            if m_up:
                ts_val = float(m_up.group(1))
            if sz > 196608:
                f.seek(sz - 196608)
                tail = f.read(196608).decode("utf-8", errors="replace")
            else:
                tail = head
            matches = _MODEL_STR_RE.findall(tail)
            if matches:
                mod = matches[-1]
    except Exception:
        pass
    _MASO_INDEX_HEADER_CACHE[cache_key] = (mtime_ns, sz, tid, sid, ts_val, mod)
    return tid, sid, ts_val, mod


def _parse_codex_jsonl_tail(jf: Path, sz: int) -> Optional[Dict[str, Any]]:
    last_u: Optional[Dict[str, Any]] = None
    last_model: Optional[str] = None
    try:
        with jf.open("rb") as f:
            if sz > 262144:
                f.seek(sz - 262144)
            tail = f.read().decode("utf-8", errors="replace")
        for ln in reversed(tail.splitlines()):
            if '"token_count"' in ln and last_u is None:
                obj = json.loads(ln)
                p = obj.get("payload") or {}
                if isinstance(p, dict) and p.get("type") == "token_count":
                    last_u = normalize_provider_usage(p, "codex", prefer_cumulative=True)
            elif '"turn_context"' in ln and last_model is None:
                obj = json.loads(ln)
                p = obj.get("payload") or {}
                if isinstance(p, dict) and isinstance(p.get("model"), str) and p["model"].strip():
                    last_model = p["model"].strip()
            if last_u is not None and last_model is not None:
                break
    except Exception:
        return None
    if last_u is not None and last_model and "model" not in last_u:
        last_u = {**last_u, "model": last_model}
    return last_u


def _match_unreferenced_maso_sessions(
    session_meta: Dict[str, Dict[str, Any]],
    enriched_streams: Dict[str, _StreamUsageData],
    maso_session_usage: Dict[str, Dict[str, Any]],
    maso_session_models: Dict[str, str],
) -> Dict[str, List[Tuple[str, Dict[str, Any], Optional[float], Optional[str]]]]:
    known_maso_asids: Set[str] = {
        str(m["agent_session_id"])
        for m in session_meta.values()
        if m.get("provider") == "maso"
        and isinstance(m.get("agent_session_id"), str)
        and m["agent_session_id"]
    }
    chat_id_to_sid: Dict[str, str] = {m["chat_id"]: s for s, m in session_meta.items()}
    unreferenced_maso = [
        (asid, u) for asid, u in maso_session_usage.items() if asid not in known_maso_asids
    ]
    if not unreferenced_maso:
        return {}
    unref_headers: List[
        Tuple[str, Dict[str, Any], Optional[str], Optional[str], Optional[float], Optional[str]]
    ] = []
    for asid, u in unreferenced_maso:
        tid, r_sid, ts_val, mod = _read_maso_index_header(asid)
        if ts_val is None and isinstance(u.get("updated_at"), str):
            dt = _parse_iso_dt(u["updated_at"])
            if dt is not None:
                ts_val = dt.timestamp()
        mod = (
            maso_session_models.get(asid)
            or (u.get("model") if isinstance(u.get("model"), str) else None)
            or mod
        )
        unref_headers.append((asid, u, tid, r_sid, ts_val, mod))

    used_unref_asids: Set[str] = set()
    for sid, meta in session_meta.items():
        if (
            meta["provider"] != "maso"
            or meta.get("agent_session_id")
            or not meta.get("archived")
            or meta.get("surface") != "workspace_session"
        ):
            continue
        sd = enriched_streams.get(sid)
        turns = list(sd.turns) if sd else []
        if not turns or any(tr.metered for tr in turns):
            continue
        last_dt = _parse_iso_dt(turns[-1].created_at)
        last_ts = last_dt.timestamp() if last_dt else None
        best_asid: Optional[str] = None
        best_mod: Optional[str] = None
        for asid, _u, _tid, r_sid, _ts_val, mod in unref_headers:
            if asid in used_unref_asids:
                continue
            if r_sid == sid:
                best_asid, best_mod = asid, mod
                break
        if best_asid is None and last_ts is not None:
            cands = [
                (abs(ts_val - last_ts), asid, mod)
                for asid, _u, _tid, _rsid, ts_val, mod in unref_headers
                if asid not in used_unref_asids and ts_val is not None
            ]
            if cands:
                diff_s, cand_asid, cand_mod = min(cands, key=lambda x: x[0])
                if diff_s < 60.0:
                    best_asid, best_mod = cand_asid, cand_mod
        if best_asid is not None:
            used_unref_asids.add(best_asid)
            meta["agent_session_id"] = best_asid
            if best_mod and not meta.get("model"):
                meta["model"] = best_mod

    rotated_by_sid: Dict[str, List[Tuple[str, Dict[str, Any], Optional[float], Optional[str]]]] = {}
    for asid, u, tid, r_sid, ts_val, mod in unref_headers:
        if asid in used_unref_asids:
            continue
        target_sid = None
        if r_sid and r_sid in session_meta:
            target_sid = r_sid
        elif tid and tid in chat_id_to_sid:
            target_sid = chat_id_to_sid[tid]
        if target_sid:
            used_unref_asids.add(asid)
            rotated_by_sid.setdefault(target_sid, []).append((asid, u, ts_val, mod))
    return rotated_by_sid
