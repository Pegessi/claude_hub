"""Helper dataclasses and pure aggregation utilities for token-usage accounting."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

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
    k = lambda m: (m.usage.total, m.usage.gross_total, m.turns)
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
    children_raw = usage_raw.get("children")
    if isinstance(children_raw, dict):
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
                            tm.strip() if isinstance(tm, str) and tm.strip() else None,
                        )
                        child_accum.add_accum(t_acc)
        else:
            child_accum.add_dict(children_raw, source=provider)

    by_model: Dict[str, Tuple[_CountersAccum, _CountersAccum]] = {}
    by_m_raw = usage_raw.get("by_model")
    if isinstance(by_m_raw, dict) and by_m_raw:
        c_m_bucks: Dict[str, _CountersAccum] = {}
        for _, (c_acc, c_mod) in children_by_thread.items():
            if c_mod or default_model:
                c_m_bucks.setdefault(str(c_mod or default_model), _CountersAccum()).add_accum(c_acc)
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
        for _, (c_acc, c_mod) in children_by_thread.items():
            em = c_mod or default_model
            if em and c_acc.is_nonzero():
                mp, cp = by_model.get(em, (_CountersAccum(), _CountersAccum()))
                cp.add_accum(c_acc)
                by_model[em] = (mp, cp)

    metered = main_accum.is_nonzero() or child_accum.is_nonzero()
    args = (turn_id_str, seq, created_at_str, status, provider, default_model, metered)
    return _TurnUsageRecord(*args, main_accum, child_accum, children_by_thread, by_model)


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


def _parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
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


def _turn_local_date(turn: _TurnUsageRecord, target_tz: tzinfo) -> Optional[date]:
    dt = _parse_iso_dt(turn.created_at)
    return dt.astimezone(target_tz).date() if dt is not None else None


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
