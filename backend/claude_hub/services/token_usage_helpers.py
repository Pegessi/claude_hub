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
        inp = max(0, self.input - other.input)
        cached = min(inp, max(0, self.cached - other.cached))
        unc, cw = max(0, inp - cached), max(0, self.cache_write - other.cache_write)
        out, reas = max(0, self.output - other.output), max(0, self.reasoning - other.reasoning)
        tot = unc + out if (inp or out or cached) else max(0, self.total - other.total)
        grs = inp + out if (inp or out or cached) else max(0, self.gross_total - other.gross_total)
        return _CountersAccum(inp, unc, cached, cw, out, reas, tot, grs)

    def is_nonzero(self) -> bool:
        return any(getattr(self, k) > 0 for k in _COUNTER_FIELDS)

    def to_model(self) -> _tu.TokenCounters:
        return _tu.TokenCounters(**self.__dict__)


def _sum_acc(*items: _CountersAccum) -> _CountersAccum:
    acc = _CountersAccum()
    for it in items:
        acc.add_accum(it)
    return acc


def _min_accum(a: _CountersAccum, b: _CountersAccum) -> _CountersAccum:
    unc, cached = min(a.uncached_input, b.uncached_input), min(a.cached, b.cached)
    inp = (unc + cached) if (unc or cached) else min(a.input, b.input)
    unc, cw = ((inp - cached) if inp > unc + cached else unc), min(a.cache_write, b.cache_write)
    out, reas = min(a.output, b.output), min(a.reasoning, b.reasoning)
    tot = (unc + out) if (inp or out or cached) else min(a.total, b.total)
    grs = (inp + out) if (inp or out or cached) else min(a.gross_total, b.gross_total)
    return _CountersAccum(inp, unc, cached, cw, out, reas, tot, grs)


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
    tab_id: Optional[str] = None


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
    raw_tab_id = raw_ev.get("tab_id")
    tab_id_str = raw_tab_id.strip() if isinstance(raw_tab_id, str) and raw_tab_id.strip() else None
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
            turn_id_str,
            seq,
            created_at_str,
            status,
            provider,
            default_model,
            False,
            tab_id=tab_id_str,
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
        rem_c_ov = _CountersAccum()
        for _, (c_acc, c_mod) in children_by_thread.items():
            if c_mod:
                c_m_bucks.setdefault(str(c_mod), _CountersAccum()).add_accum(c_acc)
            else:
                rem_c_ov.add_accum(c_acc)
        if not children_by_thread and child_accum.is_nonzero():
            if children_mod:
                c_m_bucks.setdefault(str(children_mod), _CountersAccum()).add_accum(child_accum)
            else:
                rem_c_ov.add_accum(child_accum)
        for m_name, m_u in by_m_raw.items():
            if isinstance(m_name, str) and m_name.strip() and isinstance(m_u, dict):
                mk, tot_m = m_name.strip(), _CountersAccum()
                tot_m.add_dict(m_u, source=provider)
                if tot_m.is_nonzero():
                    cp = c_m_bucks.pop(mk, _CountersAccum())
                    is_m = (
                        cp.gross_total > tot_m.gross_total
                        and mk == default_model
                        and len(by_m_raw) > 1
                        and tot_m.gross_total <= main_accum.gross_total
                    )
                    act_cp = _min_accum(tot_m.subtract_accum(main_accum) if is_m else tot_m, cp)
                    rem_c_ov.add_accum(cp.subtract_accum(act_cp))
                    by_model[mk] = (tot_m.subtract_accum(act_cp), act_cp)
        for cp in c_m_bucks.values():
            rem_c_ov.add_accum(cp)
        for mk in list(by_model.keys()) if rem_c_ov.is_nonzero() else []:
            mp, cp = by_model[mk]
            hd = (
                mp.subtract_accum(main_accum) if (mk == default_model and len(by_model) > 1) else mp
            )
            if hd.is_nonzero() and rem_c_ov.is_nonzero():
                sh = _min_accum(hd, rem_c_ov)
                by_model[mk], rem_c_ov = (
                    mp.subtract_accum(sh),
                    _sum_acc(cp, sh),
                ), rem_c_ov.subtract_accum(sh)
        for mc, cp in c_m_bucks.items() if rem_c_ov.is_nonzero() else []:
            if mc not in by_model and cp.is_nonzero() and rem_c_ov.is_nonzero():
                ad = _min_accum(cp, rem_c_ov)
                by_model[mc], rem_c_ov = (_CountersAccum(), ad), rem_c_ov.subtract_accum(ad)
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

    if by_model:
        bm_main = _sum_acc(*(v[0] for v in by_model.values()))
        bm_child = _sum_acc(*(v[1] for v in by_model.values()))
        if main_accum.gross_total > bm_main.gross_total:
            m_diff = main_accum.subtract_accum(bm_main)
            mk = default_model or next(iter(by_model)) or f"{provider} (unspecified)"
            mp, cp = by_model.get(mk, (_CountersAccum(), _CountersAccum()))
            by_model[mk] = (_sum_acc(mp, m_diff), cp)
        if child_accum.gross_total > bm_child.gross_total:
            c_diff = child_accum.subtract_accum(bm_child)
            ck = (
                children_mod or default_model or next(iter(by_model)) or f"{provider} (unspecified)"
            )
            mp, cp = by_model.get(ck, (_CountersAccum(), _CountersAccum()))
            by_model[ck] = (mp, _sum_acc(cp, c_diff))

    metered = main_accum.is_nonzero() or child_accum.is_nonzero()
    args = (turn_id_str, seq, created_at_str, status, provider, default_model, metered)
    return _TurnUsageRecord(
        *args,
        main_accum,
        child_accum,
        children_by_thread,
        by_model,
        child_message_ids,
        tab_id=tab_id_str,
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


@lru_cache(maxsize=32768)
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
            if old_tr.by_model:
                new_by_m = {k: (_sum_acc(v[0]), _sum_acc(v[1])) for k, v in old_tr.by_model.items()}
            elif old_tr.main_usage.is_nonzero() or old_tr.child_usage.is_nonzero():
                base_mk = old_tr.model or t_mod
                new_by_m = {base_mk: (_sum_acc(old_tr.main_usage), _sum_acc(old_tr.child_usage))}
            else:
                new_by_m = {}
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
            tab_id=old_tr.tab_id,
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
        tab_id=ct.tab_id,
    )


def recover_retired_workspace_sessions(
    session_meta: Dict[str, Dict[str, Any]],
    ws_states: Dict[str, Dict[str, Any]],
    streams_by_session: Dict[str, _StreamUsageData],
    tabs_ws_names: Dict[str, str],
) -> None:
    """Register retired workspace worker/reviewer sessions still present in streams or tasks."""
    task_session_roles: Dict[str, Tuple[str, str, Optional[str], Optional[str]]] = {}
    for w_key, ws_doc in ws_states.items():
        raw_tasks = ws_doc.get("tasks")
        t_list: List[Any] = raw_tasks if isinstance(raw_tasks, list) else []
        for t in t_list:
            if not isinstance(t, dict):
                continue
            ca = str(t.get("started_at") or t.get("created_at") or "") or None
            t_at = str(t.get("agent_type") or "") or None
            w_sid = t.get("session_id")
            if isinstance(w_sid, str) and w_sid and w_sid not in session_meta:
                task_session_roles.setdefault(w_sid, (w_key, "worker", ca, t_at))
            r_sid = t.get("review_session_id")
            if (
                isinstance(r_sid, str)
                and r_sid
                and not r_sid.startswith("subagent-reviewer:")
                and r_sid not in session_meta
            ):
                task_session_roles[r_sid] = (w_key, "reviewer", ca, t_at)

    _k13 = "chat_id session_id title provider model surface role workspace_id workspace_name archived parent_chat_id agent_session_id created_at".split()
    _mk_sm = lambda *vals: dict(zip(_k13, vals))
    existing_chat_ids = {
        str(m["chat_id"])
        for m in session_meta.values()
        if isinstance(m, dict) and isinstance(m.get("chat_id"), str) and m["chat_id"]
    }
    for sid, sd in streams_by_session.items():
        if sid in session_meta or not sd.turns:
            continue
        parts = sd.stream_name.split("/")
        r_ws = (
            parts[1]
            if (len(parts) >= 4 and parts[0] == "workspaces" and parts[2] == "agent_streams")
            else None
        )
        role, ca = "worker", sd.turns[0].created_at
        if sid in task_session_roles:
            t_ws, role, t_ca, _ = task_session_roles[sid]
            r_ws, ca = (r_ws or t_ws), (ca or t_ca)
        elif any((tr.turn_id or "").startswith("review:") for tr in sd.turns):
            role = "reviewer"
        prov = next((tr.provider for tr in sd.turns if tr.provider != "unknown"), "unknown")
        if prov == "terminal":
            continue
        mod = next((tr.model for tr in sd.turns if tr.model), None)
        orig_tab_id = next((tr.tab_id for tr in sd.turns if tr.tab_id), None)
        if r_ws == "terminal-tabs" and orig_tab_id and orig_tab_id in existing_chat_ids:
            continue
        if not r_ws:
            if sid.startswith("terminal-tab-"):
                tid = orig_tab_id or sid.removeprefix("terminal-tab-")
                session_meta[sid] = _mk_sm(
                    tid,
                    sid,
                    tid[:8],
                    prov,
                    mod,
                    "direct_chat",
                    "chat",
                    None,
                    None,
                    True,
                    None,
                    None,
                    ca,
                )
                existing_chat_ids.add(tid)
            continue
        ws_n = _resolve_workspace_display_name(r_ws, ws_states.get(r_ws, {}), tabs_ws_names)
        session_meta[sid] = _mk_sm(
            orig_tab_id or sid,
            sid,
            sid,
            prov,
            mod,
            "workspace_session",
            role,
            r_ws,
            ws_n,
            True,
            None,
            None,
            ca,
        )
        existing_chat_ids.add(orig_tab_id or sid)

    for sid, (t_ws, role, t_ca, t_at) in task_session_roles.items():
        if sid in session_meta or not t_at or t_at == "terminal":
            continue
        ws_n = _resolve_workspace_display_name(t_ws, ws_states.get(t_ws, {}), tabs_ws_names)
        session_meta[sid] = _mk_sm(
            sid, sid, sid, t_at, None, "workspace_session", role, t_ws, ws_n, True, None, None, t_ca
        )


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


def _parse_cursor_root_blob_details(
    buf: bytes,
) -> Tuple[int, Optional[float], Dict[str, Tuple[Optional[float], Optional[str]]]]:
    pos, n = 0, len(buf)
    used_tok = 0
    started_ts: Optional[float] = None
    subagent_states: Dict[str, Tuple[Optional[float], Optional[str]]] = {}
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        if tag == 0:
            break
        fn, wt = tag >> 3, tag & 0x7
        if wt == 0:
            val, pos = _read_varint(buf, pos)
            if fn == 26 and val > 1_000_000_000_000:
                started_ts = val / 1000.0
        elif wt == 1:
            pos += 8
        elif wt == 2:
            length, pos = _read_varint(buf, pos)
            send = min(n, pos + length)
            if fn == 5 and length > 0:
                spos = pos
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
            elif fn == 16 and length > 0:
                mpos = pos
                sub_id: Optional[str] = None
                sub_ts: Optional[float] = None
                sub_mod: Optional[str] = None
                while mpos < send:
                    mtag, mpos = _read_varint(buf, mpos)
                    mfn, mwt = mtag >> 3, mtag & 0x7
                    if mwt == 2:
                        mlen, mpos = _read_varint(buf, mpos)
                        mend = min(send, mpos + mlen)
                        if mfn == 1:
                            sub_id = buf[mpos:mend].decode("utf-8", errors="replace").strip()
                        elif mfn == 2:
                            vpos = mpos
                            c_ms = u_ms = 0
                            while vpos < mend:
                                vtag, vpos = _read_varint(buf, vpos)
                                vfn, vwt = vtag >> 3, vtag & 0x7
                                if vwt == 0:
                                    vval, vpos = _read_varint(buf, vpos)
                                    if vfn == 2:
                                        c_ms = vval
                                    elif vfn == 3:
                                        u_ms = vval
                                elif vwt == 2:
                                    vlen, vpos = _read_varint(buf, vpos)
                                    vend = min(mend, vpos + vlen)
                                    if vfn == 5:
                                        ms = (
                                            buf[vpos:vend].decode("utf-8", errors="replace").strip()
                                        )
                                        if ms and ms != "default":
                                            sub_mod = ms
                                    vpos = vend
                                elif vwt == 1:
                                    vpos += 8
                                elif vwt == 5:
                                    vpos += 4
                                else:
                                    break
                            best_ms = u_ms or c_ms
                            if best_ms > 1_000_000_000_000:
                                sub_ts = best_ms / 1000.0
                        mpos = mend
                    elif mwt == 0:
                        _, mpos = _read_varint(buf, mpos)
                    else:
                        break
                if sub_id:
                    subagent_states[sub_id] = (sub_ts, sub_mod)
            pos = send
        elif wt == 5:
            pos += 4
        else:
            break
    return used_tok, started_ts, subagent_states


def _extract_cursor_store_details(
    db_p: Path,
) -> Tuple[
    int,
    Optional[float],
    Optional[str],
    Optional[str],
    Dict[str, Tuple[Optional[float], Optional[str]]],
]:
    used_tok = 0
    created_ts: Optional[float] = None
    model: Optional[str] = None
    parent_id: Optional[str] = None
    sub_states: Dict[str, Tuple[Optional[float], Optional[str]]] = {}
    try:
        conn = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True, timeout=0.5)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key='0'").fetchone()
            if row and row[0]:
                meta_obj = json.loads(bytes.fromhex(str(row[0])).decode("utf-8", errors="replace"))
                ca_ms = meta_obj.get("createdAt")
                if isinstance(ca_ms, (int, float)) and ca_ms > 1_000_000_000_000:
                    created_ts = float(ca_ms) / 1000.0
                lm = meta_obj.get("lastUsedModel")
                if isinstance(lm, str) and lm.strip() and lm.strip() != "default":
                    model = lm.strip()
                si = meta_obj.get("subagentInfo")
                if isinstance(si, dict):
                    pid = si.get("rootParentAgentId") or si.get("parentAgentId")
                    if isinstance(pid, str) and pid.strip():
                        parent_id = pid.strip()
                rid = meta_obj.get("latestRootBlobId")
                if isinstance(rid, str) and rid:
                    brow = conn.execute("SELECT data FROM blobs WHERE id=?", (rid,)).fetchone()
                    if brow and brow[0]:
                        used_tok, blob_ts, sub_states = _parse_cursor_root_blob_details(
                            bytes(brow[0])
                        )
                        if created_ts is None and blob_ts is not None:
                            created_ts = blob_ts
        finally:
            conn.close()
    except Exception:
        pass
    return used_tok, created_ts, model, parent_id, sub_states


def _extract_cursor_root_used_tokens(db_p: Path) -> int:
    return _extract_cursor_store_details(db_p)[0]


_TAB_ID_RE = re.compile(r"CLAUDE_HUB_TAB_ID=([0-9a-fA-F-]{36})")
_REPORT_SID_RE = re.compile(
    r"(?:claude-hub session report |/api/workspaces/sessions/)([A-Za-z0-9_-]+)"
)
_UPDATED_AT_RE = re.compile(r'"updated_at"\s*:\s*([0-9.]+)')
_CREATED_AT_RE = re.compile(r'"created_at"\s*:\s*([0-9.]+)')
_MODEL_STR_RE = re.compile(r'"model"\s*:\s*"([^"]+)"')
_MASO_INDEX_HEADER_CACHE: Dict[
    str, Tuple[int, int, Optional[str], Optional[str], Optional[float], Optional[str]]
] = {}


def _read_maso_index_header(
    agent_sid: str,
) -> Tuple[Optional[str], Optional[str], Optional[float], Optional[str]]:
    s_dir = Path.home() / ".maso" / "sessions" / agent_sid
    idx_p = s_dir / "index.json"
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
    meta_p = s_dir / "index.meta.json"
    if meta_p.is_file():
        try:
            with meta_p.open("rb") as mf:
                m_head = mf.read(1024).decode("utf-8", errors="replace")
            m_up = _UPDATED_AT_RE.search(m_head) or _CREATED_AT_RE.search(m_head)
            if m_up:
                ts_val = float(m_up.group(1))
            m_mod = _MODEL_STR_RE.search(m_head)
            if m_mod and m_mod.group(1).strip():
                mod = m_mod.group(1).strip()
        except Exception:
            pass
    try:
        for hp in (s_dir / "archive.0.json", idx_p):
            if not hp.is_file():
                continue
            with hp.open("rb") as f:
                head = f.read(65536).decode("utf-8", errors="replace")
                if tid is None:
                    m_tab = _TAB_ID_RE.search(head)
                    if m_tab:
                        tid = m_tab.group(1)
                if sid is None:
                    m_sess = _REPORT_SID_RE.search(head)
                    if m_sess:
                        sid = m_sess.group(1)
                if hp == idx_p:
                    m_up = _UPDATED_AT_RE.search(head[:256]) or _CREATED_AT_RE.search(head[:256])
                    if m_up:
                        ts_val = float(m_up.group(1))
                    if mod is None:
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


def _build_session_meta_and_subagents(
    tabs: List[Dict[str, Any]],
    subagents: List[Dict[str, Any]],
    ws_states: Dict[str, Dict[str, Any]],
    streams_by_session: Dict[str, _StreamUsageData],
    maso_session_models: Dict[str, str],
) -> Tuple[Dict[str, str], Dict[str, List[Dict[str, Any]]], Dict[str, Dict[str, Any]]]:
    tab_by_id: Dict[str, Dict[str, Any]] = {}
    tabs_ws_names: Dict[str, str] = {}
    for tab in tabs:
        tid = tab.get("id")
        if isinstance(tid, str) and tid:
            tab_by_id[tid] = tab
        w_id, w_name = tab.get("workspace_id"), tab.get("workspace_name")
        if isinstance(w_id, str) and w_id and isinstance(w_name, str) and w_name.strip():
            tabs_ws_names[w_id] = w_name.strip()

    subagent_by_tab_id: Dict[str, Dict[str, Any]] = {}
    subagent_id_to_tab_id: Dict[str, str] = {}
    task_review_sub_tids_by_task: Dict[str, List[str]] = {}
    subagents_by_parent_tab: Dict[str, List[Dict[str, Any]]] = {}
    seen_parent_sub_pairs: Set[Tuple[str, str]] = set()
    for sub in subagents:
        sub_tid = sub.get("tab_id")
        sub_id = sub.get("id")
        if isinstance(sub_tid, str) and sub_tid:
            subagent_by_tab_id[sub_tid] = sub
            if isinstance(sub_id, str) and sub_id:
                subagent_id_to_tab_id[sub_id] = sub_tid
            raw_cid = sub.get("call_id")
            if not isinstance(raw_cid, str) or not raw_cid:
                t_list = sub.get("turns")
                if isinstance(t_list, list) and t_list and isinstance(t_list[0], dict):
                    raw_cid = t_list[0].get("call_id")
            if isinstance(raw_cid, str) and raw_cid.startswith("task-review:"):
                parts = raw_cid.split(":")
                if len(parts) >= 2 and parts[1]:
                    task_review_sub_tids_by_task.setdefault(parts[1], []).append(sub_tid)
        parent_tid = sub.get("parent_tab_id")
        if isinstance(parent_tid, str) and parent_tid and isinstance(sub_tid, str) and sub_tid:
            seen_parent_sub_pairs.add((parent_tid, sub_tid))
            subagents_by_parent_tab.setdefault(parent_tid, []).append(sub)
    for tab in tabs:
        t_tid, t_sub_id = tab.get("id"), tab.get("subagent_id")
        if isinstance(t_tid, str) and t_tid and isinstance(t_sub_id, str) and t_sub_id:
            subagent_id_to_tab_id.setdefault(t_sub_id, t_tid)
    for tab in tabs:
        tid, p_tid = tab.get("id"), tab.get("parent_tab_id")
        if (
            isinstance(tid, str)
            and tid
            and isinstance(p_tid, str)
            and p_tid
            and (p_tid, tid) not in seen_parent_sub_pairs
        ):
            seen_parent_sub_pairs.add((p_tid, tid))
            syn = dict(subagent_by_tab_id.get(tid) or {}, tab_id=tid, parent_tab_id=p_tid)
            syn.setdefault("created_at", tab.get("created_at"))
            syn.setdefault("parent_task_id", tab.get("parent_task_id"))
            subagents_by_parent_tab.setdefault(p_tid, []).append(syn)

    managed_tab_ids = {
        s["tab_id"]
        for wd in ws_states.values()
        for s in (wd.get("sessions") or [])
        if isinstance(s, dict) and isinstance(s.get("tab_id"), str)
    }
    managed_tab_ids |= {
        t["id"]
        for t in tabs
        if isinstance(t.get("managed_session_id"), str)
        and t["managed_session_id"]
        and isinstance(t.get("id"), str)
    }

    _skeys = "chat_id session_id title provider model surface role workspace_id workspace_name archived parent_chat_id agent_session_id created_at".split()
    _smeta = lambda a, b: dict(zip(_skeys, [*a, *b]))
    _opt_s = lambda v: str(v) if v else None
    session_meta: Dict[str, Dict[str, Any]] = {}
    for tab in tabs:
        tid = tab.get("id")
        if not isinstance(tid, str) or not tid or tid in managed_tab_ids:
            continue
        at = str(tab.get("agent_type") or "terminal")
        if at == "terminal" and str(tab.get("session_kind") or "terminal") == "terminal":
            continue
        sid, sr = f"terminal-tab-{tid}", subagent_by_tab_id.get(tid) or {}
        p_cid = _opt_s(sr.get("parent_tab_id") or tab.get("parent_tab_id"))
        asid, t_ws = _opt_s(tab.get("agent_session_id")), _opt_s(tab.get("workspace_id"))
        is_sub = bool(tid in subagent_by_tab_id or p_cid or tab.get("subagent_id"))
        w_nm = _opt_s(tab.get("workspace_name") or (tabs_ws_names.get(t_ws) if t_ws else None))
        mod = (
            _parse_env_model(tab.get("env"))
            or _opt_s(sr.get("model"))
            or (maso_session_models.get(asid) if asid else None)
        )
        surf = "subagent_chat" if is_sub else "direct_chat"
        role = str(tab.get("workspace_role") or ("subagent" if is_sub else "chat"))
        tn, arch, ca = (
            str(tab.get("name") or sr.get("name") or tid[:8]),
            bool(tab.get("archived", False)),
            _opt_s(tab.get("created_at")),
        )
        a1, a2 = (tid, sid, tn, at, mod, surf, role), (t_ws, w_nm, arch, p_cid, asid, ca)
        session_meta[sid] = _smeta(a1, a2)

    for sub in subagents:
        sub_tid = sub.get("tab_id")
        if isinstance(sub_tid, str) and sub_tid and f"terminal-tab-{sub_tid}" not in session_meta:
            sp, s_ws = str(sub.get("agent_type") or sub.get("provider") or "unknown"), _opt_s(
                sub.get("workspace_id")
            )
            s_wn = _opt_s(
                sub.get("workspace_name")
                or (
                    _resolve_workspace_display_name(s_ws, ws_states.get(s_ws, {}), tabs_ws_names)
                    if s_ws
                    else None
                )
            )
            sid, title = (
                f"terminal-tab-{sub_tid}",
                str(sub.get("name") or f"Subagent {sp} ({sub_tid[:8]})").strip(),
            )
            a1 = (sub_tid, sid, title, sp, _opt_s(sub.get("model")), "subagent_chat", "subagent")
            a2 = (
                s_ws,
                s_wn,
                True,
                _opt_s(sub.get("parent_tab_id")),
                None,
                _opt_s(sub.get("created_at")),
            )
            session_meta[sid] = _smeta(a1, a2)

    for ws_id, ws_doc in ws_states.items():
        ws_name = _resolve_workspace_display_name(ws_id, ws_doc, tabs_ws_names)
        raw_sessions = ws_doc.get("sessions")
        for sess in raw_sessions if isinstance(raw_sessions, list) else []:
            if not isinstance(sess, dict) or not isinstance(sess.get("id"), str) or not sess["id"]:
                continue
            sid, tab_id = sess["id"], str(sess.get("tab_id") or sess["id"])
            lt = tab_by_id.get(tab_id, {})
            at = str(sess.get("agent_type") or lt.get("agent_type") or "unknown")
            if at == "terminal":
                continue
            asid = _opt_s(sess.get("agent_session_id") or lt.get("agent_session_id"))
            mod = (
                _parse_env_model(sess.get("env"))
                or _parse_env_model(lt.get("env"))
                or (maso_session_models.get(asid) if asid else None)
            )
            arch = bool(
                sess.get("archived")
                or lt.get("archived")
                or str(sess.get("status") or "") in ("stopped", "archived")
            )
            role = str(sess.get("role") or lt.get("workspace_role") or "worker")
            sn = str(sess.get("title") or lt.get("name") or sid)
            pc, ca = _opt_s(lt.get("parent_tab_id")), _opt_s(
                sess.get("created_at") or lt.get("created_at")
            )
            a1 = (tab_id, sid, sn, at, mod, "workspace_session", role)
            a2 = (ws_id, ws_name, arch, pc, asid, ca)
            session_meta[sid] = _smeta(a1, a2)

    recover_retired_workspace_sessions(session_meta, ws_states, streams_by_session, tabs_ws_names)

    for ws_id, ws_doc in ws_states.items():
        ws_name = _resolve_workspace_display_name(ws_id, ws_doc, tabs_ws_names)
        raw_tasks = ws_doc.get("tasks")
        for t in raw_tasks if isinstance(raw_tasks, list) else []:
            if not isinstance(t, dict) or not isinstance(t.get("id"), str):
                continue
            tid, w_sid, rs_i = (
                t["id"],
                _opt_s(t.get("session_id")),
                _opt_s(t.get("review_session_id")),
            )
            w_cid = session_meta[w_sid]["chat_id"] if (w_sid and w_sid in session_meta) else None
            cands = list(task_review_sub_tids_by_task.get(tid, []))
            if rs_i and rs_i.startswith("subagent-reviewer:"):
                sa_tid = subagent_id_to_tab_id.get(rs_i.split(":", 1)[1].strip())
                if sa_tid and sa_tid not in cands:
                    cands.insert(0, sa_tid)
            for sa_tid in cands:
                s_meta = session_meta.get(f"terminal-tab-{sa_tid}")
                if s_meta is None:
                    continue
                s_meta["workspace_id"] = s_meta.get("workspace_id") or ws_id
                s_meta["workspace_name"] = s_meta.get("workspace_name") or ws_name
                s_meta["role"], s_meta["review_task_id"] = "reviewer", tid
                if w_cid and not s_meta.get("parent_chat_id"):
                    s_meta["parent_chat_id"] = w_cid
                    if (w_cid, sa_tid) not in seen_parent_sub_pairs:
                        seen_parent_sub_pairs.add((w_cid, sa_tid))
                        subagents_by_parent_tab.setdefault(w_cid, []).append(
                            dict(
                                tab_id=sa_tid,
                                parent_tab_id=w_cid,
                                parent_task_id=tid,
                                is_task_reviewer=True,
                                created_at=s_meta.get("created_at"),
                            )
                        )

    cid_ws: Dict[str, Tuple[str, Optional[str]]] = {}
    for sm in session_meta.values():
        if sm.get("workspace_id"):
            cid_ws[sm["chat_id"]] = cid_ws[sm["session_id"]] = (
                sm["workspace_id"],
                sm.get("workspace_name"),
            )
    for s_id, sd in streams_by_session.items():
        sm_r = session_meta.get(s_id)
        if sm_r and sm_r.get("workspace_id"):
            for tr in sd.turns:
                if tr.tab_id:
                    cid_ws.setdefault(tr.tab_id, (sm_r["workspace_id"], sm_r.get("workspace_name")))
    for _ in range(6):
        for sm in session_meta.values():
            if not sm.get("workspace_id") and sm.get("parent_chat_id") in cid_ws:
                sm["workspace_id"], sm["workspace_name"] = cid_ws[sm["chat_id"]] = cid_ws[
                    sm["parent_chat_id"]
                ]

    return tabs_ws_names, subagents_by_parent_tab, session_meta


def _attach_child_to_turns_by_date(
    turns: List[_TurnUsageRecord],
    child_id: str,
    child_acc: _CountersAccum,
    child_ts: Optional[float],
    child_mod: Optional[str],
    provider: str,
    default_model: Optional[str],
    target_tz: tzinfo,
) -> None:
    if not child_acc.is_nonzero():
        return
    c_dt = datetime.fromtimestamp(child_ts, tz=timezone.utc) if child_ts else None
    c_date = c_dt.astimezone(target_tz).date() if c_dt is not None else None
    c_iso = c_dt.isoformat() if c_dt is not None else None
    eff_cm = child_mod or default_model or f"{provider} (default)"
    target_idx = next(
        (
            i
            for i, tr in enumerate(turns)
            if child_id in tr.children_by_thread
            and (c_date is None or _turn_local_date(tr, target_tz) == c_date)
        ),
        None,
    )
    if target_idx is None and turns and c_date is not None:
        cands: List[Tuple[float, int]] = []
        for i, tr in enumerate(turns):
            if _turn_local_date(tr, target_tz) == c_date:
                t_dt = _parse_iso_dt(tr.created_at)
                cands.append((abs((t_dt - c_dt).total_seconds()) if (t_dt and c_dt) else 0.0, i))
        if cands:
            target_idx = min(cands, key=lambda x: x[0])[1]
    elif target_idx is None and turns and c_date is None:
        target_idx = len(turns) - 1

    if target_idx is not None:
        t_rec = turns[target_idx]
        new_c, new_c_map = _sum_acc(t_rec.child_usage, child_acc), dict(t_rec.children_by_thread)
        prev_c, prev_cm = new_c_map.get(child_id, (_CountersAccum(), eff_cm))
        new_c_map[child_id] = (_sum_acc(prev_c, child_acc), prev_cm or eff_cm)
        if t_rec.by_model:
            new_bm = {k: (_sum_acc(v[0]), _sum_acc(v[1])) for k, v in t_rec.by_model.items()}
        elif t_rec.main_usage.is_nonzero() or t_rec.child_usage.is_nonzero():
            new_bm = {
                t_rec.model
                or default_model
                or eff_cm: (_sum_acc(t_rec.main_usage), _sum_acc(t_rec.child_usage))
            }
        else:
            new_bm = {}
        mp, cp = new_bm.get(eff_cm, (_CountersAccum(), _CountersAccum()))
        new_bm[eff_cm] = (mp, _sum_acc(cp, child_acc))
        a1 = (
            t_rec.turn_id,
            t_rec.sequence,
            t_rec.created_at or c_iso,
            t_rec.status,
            provider,
            t_rec.model or eff_cm,
            True,
        )
        turns[target_idx] = _TurnUsageRecord(
            *a1, t_rec.main_usage, new_c, new_c_map, new_bm, t_rec.child_message_ids, t_rec.tab_id
        )
    else:
        seq, ca_v = ((turns[-1].sequence + 1) if turns else 0), (
            c_iso or (turns[-1].created_at if turns else None)
        )
        a2 = (
            f"{provider}-sub:{child_id}:{c_date or seq}",
            seq,
            ca_v,
            "completed",
            provider,
            eff_cm,
            True,
        )
        turns.append(
            _TurnUsageRecord(
                *a2,
                _CountersAccum(),
                _sum_acc(child_acc),
                {child_id: (_sum_acc(child_acc), eff_cm)},
                {eff_cm: (_CountersAccum(), _sum_acc(child_acc))},
            )
        )
