"""Token-usage aggregation service over Hub's structured stream events and state."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import httpx

from ..models.agent_stream import normalize_provider_usage
from ..models.schema_domains import token_usage as _tu
from .agent_stream.maso_http import maso_base_url
from .local_storage import connection, read_document, storage_location, unpack
from .maso_discovery import local_maso_candidates
from .runtime_isolation import resolve_runtime_home, resolve_state_root

_SEM_PROMPT = "Input includes cached prompt tokens; effective total = uncached input + output."
_PROVIDER_SEMANTICS: Dict[str, str] = {
    "codex": _SEM_PROMPT,
    "traex": _SEM_PROMPT,
    "claude": "Input includes uncached + cache read + cache write tokens; effective total = uncached input + output.",
    "maso": "Per-call LLM usage from MASO (prompt, cached, cache_write, completion, reasoning) including child sub-agents.",
    "antigravity": "Per-step usage summed across turn steps; input includes cache reads.",
    "cursor": "Reported when Cursor CLI/transcript includes token counters; ACP turns without counters are marked partial/unavailable.",
}
_MODEL_ENV_KEYS = "CLAUDE_MODEL ANTHROPIC_MODEL CODEX_MODEL TRAEX_MODEL MASO_MODEL CURSOR_MODEL ANTIGRAVITY_MODEL MODEL".split()
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
_LOCAL_TZ = datetime.now().astimezone().tzinfo or timezone.utc
_COUNTER_FIELDS = (
    "input uncached_input cached cache_write output reasoning total gross_total".split()
)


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
        # Historical Claude records stored uncached input_tokens in `input` without cache_read/write.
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


_STREAM_USAGE_CACHE: Dict[Tuple[str, str], Tuple[int, int, _StreamUsageData]] = {}
_WS_STATE_ROW_CACHE: Dict[Tuple[str, str], Tuple[str, List[Any], List[Any], Dict[str, Any]]] = {}
_MASO_HTTP_CACHE: Dict[Tuple[str, ...], Tuple[float, Dict[str, Any], Dict[str, str], str]] = {}
_MASO_HTTP_TTL_SECONDS = 5.0
_RESPONSE_SNAPSHOT_CACHE: Dict[Tuple[Any, ...], Tuple[str, _tu.TokenUsageResponse]] = {}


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


def _resolve_active_state_root() -> Path:
    wm = sys.modules.get("claude_hub.services.workspace_manager")
    sr = getattr(wm, "STATE_ROOT", None) if wm is not None else None
    return sr if isinstance(sr, Path) else resolve_state_root()


_SQL_STREAM_SEQ = "SELECT s.id, s.name, s.generation, s.dictionary, coalesce((SELECT max(e.sequence) FROM stream_events e WHERE e.name = s.id AND e.kind = 'turn_completed'), -1) FROM streams s"
_SQL_DOC_DIG = """SELECT name, key, digest FROM document_rows WHERE name IN ('tabs.json', 'subagents.json', 'workspaces/index.json') OR (name LIKE '%/state.json' AND (key LIKE '["sessions",%' OR key LIKE '["tasks",%' OR key = '[]')) ORDER BY name, key"""


def _compute_runtime_fingerprint_sync() -> Tuple[str, str]:
    r_home, s_root = resolve_runtime_home(), _resolve_active_state_root()
    anchor = r_home / "tabs.json"
    db_file, _ = storage_location(anchor)
    h = hashlib.blake2b(f"{r_home}|{s_root}".encode("utf-8"), digest_size=16)
    if db_file.exists():
        try:
            with connection(anchor) as db:
                for r in db.execute(_SQL_STREAM_SEQ + " ORDER BY s.id").fetchall():
                    h.update(f"s:{r[0]}:{r[1]}:{r[4]};".encode("utf-8"))
                for dn, dk, dd in db.execute(_SQL_DOC_DIG).fetchall():
                    h.update(f"d:{dn}:{dk}:{dd};".encode("utf-8"))
        except OSError:
            pass
    for child in sorted(s_root.iterdir()) if s_root.is_dir() else []:
        if child.is_dir():
            sdir = child / "agent_streams"
            for jf in [
                child / "state.json",
                *(sorted(sdir.glob("*.jsonl")) if sdir.is_dir() else []),
            ]:
                if jf.is_file():
                    st = jf.stat()
                    h.update(f"f:{jf}:{st.st_mtime_ns}:{st.st_size};".encode("utf-8"))
    return str(db_file), h.hexdigest()


def _load_all_streams_usage_sync(anchor_path: Path) -> Dict[str, _StreamUsageData]:
    db_file, _ = storage_location(anchor_path)
    by_session: Dict[str, _StreamUsageData] = {}
    if db_file.exists():
        try:
            with connection(anchor_path) as db:
                stream_rows = db.execute(_SQL_STREAM_SEQ).fetchall()
                if stream_rows:
                    db_key = str(db_file)
                    stream_by_id: Dict[int, Tuple[str, int, bytes]] = {}
                    need_fetch_ids: List[int] = []
                    for row in stream_rows:
                        sid_int, sname, gen = int(row[0]), str(row[1]), int(row[2])
                        dictionary, max_seq = bytes(row[3]), int(row[4])
                        stream_by_id[sid_int] = (sname, gen, dictionary)
                        cache_key = (db_key, sname)
                        cached = _STREAM_USAGE_CACHE.get(cache_key)
                        if cached is not None and cached[0] == gen and cached[1] == max_seq:
                            continue
                        if max_seq < 0:
                            empty_sd = _StreamUsageData(sname, _session_id_from_stream_name(sname))
                            _STREAM_USAGE_CACHE[cache_key] = (gen, -1, empty_sd)
                        else:
                            need_fetch_ids.append(sid_int)

                    if need_fetch_ids:
                        events_by_stream: Dict[int, List[Tuple[int, bytes]]] = {}
                        for idx in range(0, len(need_fetch_ids), 500):
                            chunk = need_fetch_ids[idx : idx + 500]
                            placeholders = ",".join("?" for _ in chunk)
                            for s_id, seq_num, body_blob in db.execute(
                                f"SELECT name, sequence, body FROM stream_events WHERE name IN ({placeholders}) AND kind = 'turn_completed' ORDER BY name ASC, sequence ASC",
                                chunk,
                            ).fetchall():
                                events_by_stream.setdefault(int(s_id), []).append(
                                    (int(seq_num), bytes(body_blob))
                                )

                        for sid_int in need_fetch_ids:
                            sname, gen, dictionary = stream_by_id[sid_int]
                            session_id = _session_id_from_stream_name(sname)
                            ev_list = events_by_stream.get(sid_int, [])
                            max_seq = ev_list[-1][0] if ev_list else -1
                            parsed: List[_TurnUsageRecord] = []
                            for _, body_blob in ev_list:
                                try:
                                    rec = _parse_turn_completed_event(unpack(body_blob, dictionary))
                                    if rec is not None:
                                        parsed.append(rec)
                                except Exception:
                                    pass
                            deduped = _dedupe_turn_records(parsed)
                            last_ts = deduped[-1].created_at if deduped else None
                            sd = _StreamUsageData(sname, session_id, deduped, last_ts)
                            _STREAM_USAGE_CACHE[(db_key, sname)] = (gen, max_seq, sd)

                    for _, (sname, _, _) in stream_by_id.items():
                        cached = _STREAM_USAGE_CACHE.get((db_key, sname))
                        if cached is not None:
                            stream_data = cached[2]
                            existing = by_session.get(stream_data.session_id)
                            if existing is None or len(stream_data.turns) > len(existing.turns):
                                by_session[stream_data.session_id] = stream_data
        except OSError:
            pass

    s_root = _resolve_active_state_root()
    for ws_dir in s_root.iterdir() if s_root.is_dir() else []:
        s_dir = ws_dir / "agent_streams"
        for jf in s_dir.glob("*.jsonl") if s_dir.is_dir() else []:
            sid = _session_id_from_stream_name(jf.name)
            if jf.name.endswith(".cursor.json") or sid in by_session:
                continue
            try:
                lns = jf.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            deduped = _dedupe_turn_records(
                r for r in (_safe_parse_jsonl_turn(l) for l in lns if '"turn_completed"' in l) if r
            )
            by_session[sid] = _StreamUsageData(
                str(jf), sid, deduped, deduped[-1].created_at if deduped else None
            )
    return by_session


def _safe_parse_jsonl_turn(line: str) -> Optional[_TurnUsageRecord]:
    try:
        return _parse_turn_completed_event(json.loads(line))
    except ValueError:
        return None


async def _fetch_maso_session_usage(
    base_urls: Iterable[str],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str], str]:
    url_tuple = tuple(
        sorted({u.rstrip("/") for u in base_urls if isinstance(u, str) and u.strip()})
    )
    if not url_tuple:
        return {}, {}, "empty"
    now_mono = time.monotonic()
    cached = _MASO_HTTP_CACHE.get(url_tuple)
    if cached is not None and (now_mono - cached[0]) < _MASO_HTTP_TTL_SECONDS:
        return cached[1], cached[2], cached[3]

    merged_usage: Dict[str, Dict[str, Any]] = {}
    session_models: Dict[str, str] = {}

    async def _probe_one(base_url: str) -> None:
        try:
            async with httpx.AsyncClient(timeout=1.5, trust_env=False) as client:
                u1, u2 = f"{base_url}/api/token-usage", f"{base_url}/api/sessions"
                tu_resp, sess_resp = await asyncio.gather(
                    client.get(u1), client.get(u2), return_exceptions=True
                )
                if isinstance(tu_resp, httpx.Response) and tu_resp.status_code == 200:
                    b = tu_resp.json()
                    d = (
                        b.get("data")
                        if isinstance(b, dict) and isinstance(b.get("data"), dict)
                        else (b if isinstance(b, dict) else {})
                    )
                    bs = d.get("by_session") if isinstance(d, dict) else None
                    for sid, ent in bs.items() if isinstance(bs, dict) else []:
                        norm = (
                            normalize_provider_usage(ent, "maso")
                            if isinstance(sid, str) and sid and isinstance(ent, dict)
                            else None
                        )
                        if norm is not None:
                            merged_usage[sid] = norm
                if isinstance(sess_resp, httpx.Response) and sess_resp.status_code == 200:
                    sb = sess_resp.json()
                    sl = (
                        sb.get("sessions")
                        if isinstance(sb, dict)
                        else (sb if isinstance(sb, list) else [])
                    )
                    for it in (
                        x for x in (sl if isinstance(sl, list) else []) if isinstance(x, dict)
                    ):
                        msid, mmod = it.get("session_id"), it.get("model")
                        if (
                            isinstance(msid, str)
                            and msid
                            and isinstance(mmod, str)
                            and mmod.strip()
                        ):
                            session_models[msid] = mmod.strip()
        except Exception:
            return

    await asyncio.gather(*(_probe_one(u) for u in url_tuple))
    mh = hashlib.blake2b(digest_size=8)
    for k in sorted(merged_usage):
        mh.update(
            f"{k}:{merged_usage[k].get('total', 0)}:{session_models.get(k, '')};".encode("utf-8")
        )
    maso_sig = mh.hexdigest()
    _MASO_HTTP_CACHE[url_tuple] = (now_mono, merged_usage, session_models, maso_sig)
    return merged_usage, session_models, maso_sig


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


_REV_END_KEYS = "reviewed_at review_completed_at completed_at human_acceptance_requested_at review_skipped_at".split()
_WORK_END_KEYS = "completed_at human_acceptance_requested_at review_completed_at reviewed_at review_skipped_at failed_at manual_aborted_at updated_at".split()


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


def _safe_read_document(path: Path, default: Any) -> Any:
    try:
        return read_document(path)
    except Exception:
        return default


def _load_ws_states_fast_sync(
    anchor_path: Path, state_root: Path, ws_meta_by_id: Dict[str, Dict[str, Any]]
) -> Dict[str, Dict[str, Any]]:
    db_file, _ = storage_location(anchor_path)
    ws_states: Dict[str, Dict[str, Any]] = {}
    if db_file.exists():
        try:
            with connection(anchor_path) as db:
                doc_rows = db.execute(
                    "SELECT name, layout FROM documents WHERE name LIKE '%/state.json'"
                ).fetchall()
                all_dig_rows = db.execute(
                    "SELECT name, key, digest FROM document_rows WHERE name LIKE '%/state.json' AND (key LIKE '[\"sessions\",%' OR key LIKE '[\"tasks\",%' OR key = '[]')"
                ).fetchall()
                digs_by_doc: Dict[str, List[Tuple[str, str]]] = {}
                for d_name, k_str, dig_str in all_dig_rows:
                    digs_by_doc.setdefault(str(d_name), []).append((str(k_str), str(dig_str)))

                for doc_name_raw, layout_blob in doc_rows:
                    doc_name = str(doc_name_raw)
                    try:
                        kind, _ = unpack(layout_blob)
                    except Exception:
                        continue
                    if kind == "deleted":
                        continue
                    parts = doc_name.split("/")
                    if len(parts) < 2:
                        continue
                    ws_id = parts[-2]
                    cache_key = (str(db_file), doc_name)
                    sig = "|".join(f"{r[0]}:{r[1]}" for r in sorted(digs_by_doc.get(doc_name, [])))
                    cached = _WS_STATE_ROW_CACHE.get(cache_key)
                    if cached is not None and cached[0] == sig:
                        sessions_list, tasks_list, ws_info = cached[1], cached[2], cached[3]
                    else:
                        body_rows = db.execute(
                            "SELECT key, body FROM document_rows WHERE name=? AND (key LIKE '[\"sessions\",%' OR key LIKE '[\"tasks\",%' OR key = '[]')",
                            (doc_name,),
                        ).fetchall()
                        sessions_list, tasks_list, ws_info = [], [], {}
                        for k_str, b_blob in body_rows:
                            try:
                                val = json.loads(zlib.decompress(b_blob).decode("utf-8"))
                            except Exception:
                                continue
                            if k_str == "[]" and isinstance(val, dict):
                                if isinstance(val.get("workspace"), dict):
                                    ws_info = val["workspace"]
                                sessions_list.extend(
                                    s for s in (val.get("sessions") or []) if isinstance(s, dict)
                                )
                                tasks_list.extend(
                                    t for t in (val.get("tasks") or []) if isinstance(t, dict)
                                )
                            elif k_str.startswith('["sessions",') and isinstance(val, dict):
                                sessions_list.append(val)
                            elif k_str.startswith('["tasks",') and isinstance(val, dict):
                                tasks_list.append(val)
                        _WS_STATE_ROW_CACHE[cache_key] = (sig, sessions_list, tasks_list, ws_info)
                    ws_states[ws_id] = {
                        "workspace": {**ws_meta_by_id.get(ws_id, {}), **ws_info},
                        "sessions": sessions_list,
                        "tasks": tasks_list,
                    }
        except Exception:
            pass

    cand_dirs = [c.name for c in state_root.iterdir() if c.is_dir()] if state_root.is_dir() else []
    for wid_cand in [*cand_dirs, *ws_meta_by_id.keys()]:
        if wid_cand not in ws_states:
            doc = _safe_read_document(state_root / wid_cand / "state.json", None)
            if isinstance(doc, dict):
                dw = doc.get("workspace")
                wid = str((dw if isinstance(dw, dict) else {}).get("id") or wid_cand)
                ws_states[wid] = {
                    **doc,
                    "workspace": {
                        **ws_meta_by_id.get(wid, {}),
                        **(dw if isinstance(dw, dict) else {}),
                    },
                }
    return ws_states


def _collect_state_documents_sync() -> Tuple[Any, ...]:
    r_home, s_root = resolve_runtime_home(), _resolve_active_state_root()
    tdoc = _safe_read_document(r_home / "tabs.json", {"tabs": []})
    traw = (
        tdoc if isinstance(tdoc, list) else (tdoc.get("tabs", []) if isinstance(tdoc, dict) else [])
    )
    tabs = [t for t in traw if isinstance(t, dict)] if isinstance(traw, list) else []
    sdoc = _safe_read_document(r_home / "subagents.json", {"subagents": {}})
    sraw = sdoc.get("subagents") if isinstance(sdoc, dict) else sdoc
    siter = sraw.values() if isinstance(sraw, dict) else (sraw if isinstance(sraw, list) else [])
    subagents = [s for s in siter if isinstance(s, dict)]
    wdoc = (
        _safe_read_document(s_root / "index.json", None)
        or _safe_read_document(r_home / "workspaces" / "index.json", None)
        or _safe_read_document(s_root / "workspaces.json", {"workspaces": []})
    )
    wlist = wdoc.get("workspaces") if isinstance(wdoc, dict) else []
    ws_meta = {
        w["id"]: w
        for w in (wlist if isinstance(wlist, list) else [])
        if isinstance(w, dict) and isinstance(w.get("id"), str)
    }
    return (
        tabs,
        subagents,
        _load_ws_states_fast_sync(r_home / "tabs.json", s_root, ws_meta),
        _load_all_streams_usage_sync(r_home / "tabs.json"),
    )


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


async def read_token_usage(
    *,
    workspace_id: Optional[str] = None,
    chat_id: Optional[str] = None,
    task_id: Optional[str] = None,
    include_archived: bool = True,
) -> _tu.TokenUsageResponse:
    """Aggregate token usage across Chats, Workspace Tasks, Models, and Child Agents."""
    maso_urls: Set[str] = set()
    for fn in (local_maso_candidates, lambda: [maso_base_url({})]):
        try:
            maso_urls.update(fn())
        except Exception:
            pass

    (db_key, db_fp), (maso_session_usage, maso_session_models, maso_sig) = await asyncio.gather(
        asyncio.to_thread(_compute_runtime_fingerprint_sync),
        _fetch_maso_session_usage(maso_urls),
    )
    snap_key = (db_key, workspace_id, chat_id, task_id, include_archived)
    combined_sig = f"{db_fp}:{maso_sig}"
    cached_snap = _RESPONSE_SNAPSHOT_CACHE.get(snap_key)
    if cached_snap is not None and cached_snap[0] == combined_sig:
        return cached_snap[1]

    docs = await asyncio.to_thread(_collect_state_documents_sync)
    for t in (
        x for x in docs[0] if x.get("agent_type") == "maso" and isinstance(x.get("env"), dict)
    ):
        try:
            u = maso_base_url(
                {k: v for k, v in t["env"].items() if isinstance(k, str) and isinstance(v, str)}
            )
            if u not in maso_urls:
                maso_urls.add(u)
                maso_session_usage, maso_session_models, maso_sig = await _fetch_maso_session_usage(
                    maso_urls
                )
                combined_sig = f"{db_fp}:{maso_sig}"
        except ValueError:
            pass

    bundle = (*docs, maso_session_usage, maso_session_models)
    filters = (workspace_id, chat_id, task_id, include_archived)
    response = await asyncio.to_thread(_build_token_usage_response_sync, bundle, filters)
    _RESPONSE_SNAPSHOT_CACHE[snap_key] = (combined_sig, response)
    return response


def _build_token_usage_response_sync(
    bundle: Tuple[Any, ...], filters: Tuple[Optional[str], Optional[str], Optional[str], bool]
) -> _tu.TokenUsageResponse:
    tabs, subagents, ws_states, streams_by_session = bundle[:4]
    maso_session_usage, maso_session_models = bundle[4], bundle[5]
    workspace_id, filter_chat_id, task_id, include_archived = filters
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
    subagents_by_parent_tab: Dict[str, List[Dict[str, Any]]] = {}
    seen_parent_sub_pairs: Set[Tuple[str, str]] = set()
    for sub in subagents:
        sub_tid = sub.get("tab_id")
        if isinstance(sub_tid, str) and sub_tid:
            subagent_by_tab_id[sub_tid] = sub
        parent_tid = sub.get("parent_tab_id")
        if isinstance(parent_tid, str) and parent_tid and isinstance(sub_tid, str) and sub_tid:
            seen_parent_sub_pairs.add((parent_tid, sub_tid))
            subagents_by_parent_tab.setdefault(parent_tid, []).append(sub)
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
            sp = str(sub.get("agent_type") or sub.get("provider") or "unknown")
            sid, title = (
                f"terminal-tab-{sub_tid}",
                str(sub.get("name") or f"Subagent {sp} ({sub_tid[:8]})").strip(),
            )
            a1 = (sub_tid, sid, title, sp, _opt_s(sub.get("model")), "subagent_chat", "subagent")
            a2 = (
                None,
                None,
                True,
                _opt_s(sub.get("parent_tab_id")),
                None,
                _opt_s(sub.get("created_at")),
            )
            session_meta[sid] = _smeta(a1, a2)

    for ws_id, ws_doc in ws_states.items():
        ws_name = _resolve_workspace_display_name(ws_id, ws_doc, tabs_ws_names)
        for sess in ws_doc.get("sessions") if isinstance(ws_doc.get("sessions"), list) else []:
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

    @dataclass
    class _SessionComputed:
        meta: Dict[str, Any]
        turns: List[_TurnUsageRecord]
        turns_count: int = 0
        metered_turns: int = 0
        unmetered_turns: int = 0
        supplemented_maso: bool = False
        effective_model: Optional[str] = None
        updated_at: Optional[str] = None
        main_usage: _CountersAccum = field(default_factory=_CountersAccum)
        native_child_usage: _CountersAccum = field(default_factory=_CountersAccum)
        native_children: List[_tu.ChildAgentUsageItem] = field(default_factory=list)
        model_buckets: Dict[Tuple[str, str], _ModelBucket] = field(default_factory=dict)

    computed_by_session: Dict[str, _SessionComputed] = {}
    chat_id_to_session_id: Dict[str, str] = {}

    for sid, meta in session_meta.items():
        chat_id = meta["chat_id"]
        chat_id_to_session_id[chat_id] = sid
        stream_data = streams_by_session.get(sid) or streams_by_session.get(
            f"terminal-tab-{chat_id}"
        )
        turns = list(stream_data.turns) if stream_data else []
        provider, default_model = meta["provider"], meta["model"]
        u_at = (stream_data.last_created_at if stream_data else None) or meta.get("created_at")
        comp = _SessionComputed(meta, turns, len(turns), 0, 0, False, default_model, u_at)
        native_thread_acc: Dict[str, Tuple[_CountersAccum, Optional[str], Optional[str], int]] = {}

        for turn in turns:
            t_model = turn.model or default_model
            if t_model and comp.effective_model is None:
                comp.effective_model = t_model
            if turn.metered:
                comp.metered_turns += 1
                comp.main_usage.add_accum(turn.main_usage)
                comp.native_child_usage.add_accum(turn.child_usage)
                eff_m = t_model or f"{provider} (unspecified)"
                m_items = (
                    list(turn.by_model.items())
                    if turn.by_model
                    else [(eff_m, (turn.main_usage, turn.child_usage))]
                )
                for m_name, (m_part, c_part) in m_items:
                    cc = (
                        (1 if c_part.is_nonzero() else 0)
                        if turn.by_model
                        else len(turn.children_by_thread)
                    )
                    comp.model_buckets.setdefault(
                        (provider, m_name), _ModelBucket(m_name, provider)
                    ).add(m_part, c_part, child_call_count=cc)
                for c_tid, (c_acc, c_mod) in turn.children_by_thread.items():
                    pa, pm, pt, p_cnt = native_thread_acc.get(
                        c_tid, (_CountersAccum(), None, None, 0)
                    )
                    pa.add_accum(c_acc)
                    native_thread_acc[c_tid] = (
                        pa,
                        c_mod or pm or t_model,
                        turn.turn_id or pt,
                        p_cnt + 1,
                    )
            else:
                comp.unmetered_turns += 1

        agent_sid = meta.get("agent_session_id")
        if provider == "maso" and isinstance(agent_sid, str) and agent_sid in maso_session_usage:
            maso_tot_dict = maso_session_usage[agent_sid]
            maso_tot_acc = _CountersAccum()
            maso_tot_acc.add_dict(maso_tot_dict, source="maso")
            recorded_tot = _sum_acc(comp.main_usage, comp.native_child_usage)
            delta_acc = maso_tot_acc.subtract_accum(recorded_tot)
            if delta_acc.is_nonzero():
                comp.main_usage.add_accum(delta_acc)
                comp.supplemented_maso = True
                comp.turns_count = max(1, comp.turns_count)
                comp.metered_turns = comp.turns_count
                comp.unmetered_turns = 0
                eff_m = (
                    comp.effective_model
                    or maso_session_models.get(agent_sid)
                    or str(maso_tot_dict.get("model") or "maso (session total)")
                )
                comp.effective_model = eff_m
                mb = comp.model_buckets.setdefault((provider, eff_m), _ModelBucket(eff_m, provider))
                mb.add(delta_acc, _CountersAccum(), is_turn=(recorded_tot.total == 0))

        for c_tid, (c_acc, c_mod, c_turn_id, c_cnt) in native_thread_acc.items():
            cm, clbl = c_mod or comp.effective_model, f"Sub-thread {c_tid[:12]}"
            ci = _mk_child(
                f"{sid}:thread:{c_tid}", "native_subthread", clbl, provider, cm, c_cnt, c_cnt, c_acc
            )
            ci.parent_chat_id, ci.turn_id = meta["chat_id"], c_turn_id
            comp.native_children.append(ci)
        computed_by_session[sid] = comp

    def _merge_sub(*a: Any) -> Tuple[int, int, int]:
        sc, t_acc, t_ch, t_mods, iid = a[:5]
        p_cid, p_tid = a[5] if len(a) > 5 else None, a[6] if len(a) > 6 else None
        sub_tot = _sum_acc(sc.main_usage, sc.native_child_usage)
        t_acc.add_accum(sub_tot)
        sm, st, smt = sc.meta, sc.turns_count, sc.metered_turns
        si = _mk_child(
            iid, "hub_subagent", sm["title"], sm["provider"], sc.effective_model, st, smt, sub_tot
        )
        si.parent_chat_id, si.parent_task_id = p_cid, p_tid
        t_ch.append(si)
        for k, sb in sc.model_buckets.items():
            mb = t_mods.setdefault(k, _ModelBucket(sb.model, sb.provider))
            mb.child_usage.add_accum(_sum_acc(sb.main_usage, sb.child_usage))
            mb.turns += sb.turns
            mb.child_calls += max(1, sb.turns)
        return sc.turns_count, sc.metered_turns, sc.unmetered_turns

    def _match_flt(m: Dict[str, Any], *, allow_p: bool = True) -> bool:
        if (not include_archived and m.get("archived")) or (
            workspace_id and m.get("workspace_id") != workspace_id
        ):
            return False
        fc = filter_chat_id
        return not (fc and m["chat_id"] != fc and (not allow_p or m.get("parent_chat_id") != fc))

    def _has_u(c: _SessionComputed) -> bool:
        return bool(
            c.turns_count > 0 or c.main_usage.is_nonzero() or c.native_child_usage.is_nonzero()
        )

    active_sids = {s for s, c in computed_by_session.items() if _match_flt(c.meta) and _has_u(c)}
    attached_children_by_parent_cid: Dict[str, List[_SessionComputed]] = {}
    for parent_cid, subs_list in subagents_by_parent_tab.items():
        seen_sub_sids: Set[str] = set()
        for sub in subs_list:
            sub_tid = sub.get("tab_id")
            sub_sid = (
                chat_id_to_session_id.get(sub_tid, f"terminal-tab-{sub_tid}")
                if isinstance(sub_tid, str) and sub_tid
                else ""
            )
            if sub_sid and sub_sid not in seen_sub_sids and sub_sid in active_sids:
                seen_sub_sids.add(sub_sid)
                attached_children_by_parent_cid.setdefault(parent_cid, []).append(
                    computed_by_session[sub_sid]
                )

    emitted_parent_cids: Set[str] = set()
    for s, c in computed_by_session.items():
        if (
            c.meta["surface"] != "subagent_chat"
            and not c.meta.get("parent_chat_id")
            and _match_flt(c.meta, allow_p=False)
        ):
            if s in active_sids or attached_children_by_parent_cid.get(c.meta["chat_id"]):
                emitted_parent_cids.add(c.meta["chat_id"])

    chat_summaries: List[_tu.ChatTokenUsageSummary] = []
    all_child_items: List[_tu.ChildAgentUsageItem] = []
    global_main_accum = _CountersAccum()
    global_child_accum = _CountersAccum()
    global_turns = global_metered_turns = global_unmetered_turns = 0
    global_model_buckets: Dict[Tuple[str, str], _ModelBucket] = {}
    provider_stats: Dict[str, _tu.ProviderCoverageSummary] = {}
    provider_accum: Dict[str, _CountersAccum] = {}

    for sid, comp in computed_by_session.items():
        meta = comp.meta
        is_active = sid in active_sids
        is_sub_surface = bool(meta["surface"] == "subagent_chat" or meta.get("parent_chat_id"))
        has_attached = not is_sub_surface and meta["chat_id"] in emitted_parent_cids
        if not is_active and not has_attached:
            continue

        provider = meta["provider"]
        is_child_session = bool(is_sub_surface or meta.get("role") in ("reviewer", "subagent"))
        if is_active:
            if is_child_session:
                global_child_accum.add_accum(_sum_acc(comp.main_usage, comp.native_child_usage))
            else:
                global_main_accum.add_accum(comp.main_usage)
                global_child_accum.add_accum(comp.native_child_usage)
            for k, sb in comp.model_buckets.items():
                gb = global_model_buckets.setdefault(k, _ModelBucket(sb.model, sb.provider))
                if is_child_session:
                    gb.child_usage.add_accum(_sum_acc(sb.main_usage, sb.child_usage))
                    gb.child_calls += max(1, sb.turns)
                else:
                    gb.main_usage.add_accum(sb.main_usage)
                    gb.child_usage.add_accum(sb.child_usage)
                    gb.child_calls += sb.child_calls
                gb.turns += sb.turns

            global_turns += comp.turns_count
            global_metered_turns += comp.metered_turns
            global_unmetered_turns += comp.unmetered_turns
            sem = _PROVIDER_SEMANTICS.get(
                provider, "Provider-reported token usage from completed turns."
            )
            p_stat = provider_stats.setdefault(
                provider, _tu.ProviderCoverageSummary(provider=provider, semantics_note=sem)
            )
            provider_accum.setdefault(provider, _CountersAccum()).add_accum(
                _sum_acc(comp.main_usage, comp.native_child_usage)
            )
            p_stat.chats += 1
            p_stat.turns += comp.turns_count
            p_stat.metered_turns += comp.metered_turns
            p_stat.unmetered_turns += comp.unmetered_turns
            all_child_items.extend(comp.native_children)

        chat_children: List[_tu.ChildAgentUsageItem] = list(comp.native_children)
        chat_models: Dict[Tuple[str, str], _ModelBucket] = {}
        ct_n, cm_n, cu_n = comp.turns_count, comp.metered_turns, comp.unmetered_turns
        if is_sub_surface:
            p_cid = meta.get("parent_chat_id")
            _merge_sub(comp, _CountersAccum(), all_child_items, {}, meta["chat_id"], p_cid)
            if isinstance(p_cid, str) and p_cid in emitted_parent_cids:
                continue
            chat_main, chat_child = _CountersAccum(), _sum_acc(
                comp.main_usage, comp.native_child_usage
            )
            for k, sb in comp.model_buckets.items():
                nb = _ModelBucket(sb.model, sb.provider)
                nb.turns, nb.child_calls = sb.turns, max(1, sb.turns)
                nb.child_usage.add_accum(_sum_acc(sb.main_usage, sb.child_usage))
                chat_models[k] = nb
        else:
            chat_main, chat_child = _sum_acc(comp.main_usage), _sum_acc(comp.native_child_usage)
            for k, sb in comp.model_buckets.items():
                nb = _ModelBucket(sb.model, sb.provider)
                nb.turns, nb.child_calls = sb.turns, sb.child_calls
                nb.main_usage.add_accum(sb.main_usage)
                nb.child_usage.add_accum(sb.child_usage)
                chat_models[k] = nb
            for sc in attached_children_by_parent_cid.get(meta["chat_id"], []):
                dt_t, dt_m, dt_u = _merge_sub(
                    sc, chat_child, chat_children, chat_models, sc.meta["chat_id"], meta["chat_id"]
                )
                ct_n, cm_n, cu_n = ct_n + dt_t, cm_n + dt_m, cu_n + dt_u

        c_note = _coverage_note(
            provider, ct_n, cm_n, cu_n, supplemented_from_maso=comp.supplemented_maso
        )
        c_cov, c_tot = _coverage_for_counts(ct_n, cm_n), _sum_acc(chat_main, chat_child).to_model()
        cd: Dict[str, Any] = dict(
            chat_id=meta["chat_id"], session_id=sid, title=meta["title"], provider=provider
        )
        cd.update(model=comp.effective_model, surface=meta["surface"], updated_at=comp.updated_at)
        cd.update(workspace_id=meta.get("workspace_id"), workspace_name=meta.get("workspace_name"))
        cd.update(archived=bool(meta.get("archived", False)), turns=ct_n, metered_turns=cm_n)
        cd.update(unmetered_turns=cu_n, coverage=c_cov, coverage_note=c_note)
        cd.update(usage=c_tot, main_usage=chat_main.to_model(), child_usage=chat_child.to_model())
        cd.update(
            child_count=len(chat_children),
            children=chat_children,
            by_model=_sort_models(chat_models),
        )
        chat_summaries.append(_tu.ChatTokenUsageSummary(**cd))

    chat_summaries.sort(
        key=lambda c: (c.usage.total, c.usage.gross_total, c.updated_at or ""), reverse=True
    )

    task_summaries: List[_tu.TaskTokenUsageSummary] = []
    seen_reviewer_child_ids: Set[str] = set()

    for ws_id, ws_doc in ws_states.items():
        if workspace_id and ws_id != workspace_id:
            continue
        ws_name = _resolve_workspace_display_name(ws_id, ws_doc, tabs_ws_names)
        tasks_list = ws_doc.get("tasks") if isinstance(ws_doc.get("tasks"), list) else []
        ws_sessions_list = (
            ws_doc.get("sessions") if isinstance(ws_doc.get("sessions"), list) else []
        )

        reviewer_sids_by_task: Dict[str, Set[str]] = {}
        for s in ws_sessions_list:
            if isinstance(s, dict) and s.get("role") == "reviewer" and isinstance(s.get("id"), str):
                for tk in ("task_id", "current_task_id", "last_review_task_id"):
                    if isinstance(s.get(tk), str) and s[tk]:
                        reviewer_sids_by_task.setdefault(s[tk], set()).add(s["id"])

        session_task_counts: Dict[str, int] = {}
        session_task_starts: Dict[str, List[Tuple[datetime, str]]] = {}
        for t in tasks_list:
            if not isinstance(t, dict):
                continue
            tid_v = str(t.get("id") or "")
            t_st = _parse_iso_dt(t.get("started_at") or t.get("created_at"))
            er_d = t.get("execution_ref")
            er_s = er_d.get("session_id") if isinstance(er_d, dict) else None
            cands = (
                t.get("session_id"),
                t.get("review_session_id"),
                er_s,
                *reviewer_sids_by_task.get(tid_v, set()),
            )
            for b_sid in {s for s in cands if isinstance(s, str) and s}:
                session_task_counts[b_sid] = session_task_counts.get(b_sid, 0) + 1
                if t_st is not None and tid_v:
                    session_task_starts.setdefault(b_sid, []).append((t_st, tid_v))
        for b_sid in session_task_starts:
            session_task_starts[b_sid].sort(key=lambda x: x[0])

        for t in tasks_list:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("id") or "")
            if not tid or (task_id and tid != task_id):
                continue

            worker_sid, rs_i = _opt_s(t.get("session_id")), _opt_s(t.get("review_session_id"))
            rev_extra = sorted(reviewer_sids_by_task.get(tid, set()))
            reviewer_sids = list(dict.fromkeys(([rs_i] if rs_i else []) + rev_extra))
            reviewer_sid = reviewer_sids[0] if reviewer_sids else None
            raw_er, raw_sr = t.get("execution_ref"), t.get("source")
            exec_ref: Dict[str, Any] = raw_er if isinstance(raw_er, dict) else {}
            source_ref: Dict[str, Any] = raw_sr if isinstance(raw_sr, dict) else {}
            source_tab_id = _opt_s(source_ref.get("tab_id"))
            task_ctrl = str(t.get("execution_control") or t.get("control") or "workspace")
            worker_accum = _CountersAccum()
            reviewer_accum, child_accum = _CountersAccum(), _CountersAccum()
            task_children: List[_tu.ChildAgentUsageItem] = []
            task_models: Dict[Tuple[str, str], _ModelBucket] = {}
            task_turns = task_metered = task_unmetered = 0
            shared_backfill_skipped = False
            seen_parent_tabs: Set[str] = set()
            t_start_dt = _parse_iso_dt(t.get("started_at") or t.get("created_at"))

            def _next_s(s: Optional[str]) -> Optional[datetime]:
                if not s or not t_start_dt:
                    return None
                pts = session_task_starts.get(s, [])
                return next((os for os, ot in pts if ot != tid and os > t_start_dt), None)

            def _attribute_session_turns(target_sid: str, role: str) -> None:
                nonlocal task_turns, task_metered, task_unmetered, shared_backfill_skipped
                comp = computed_by_session.get(target_sid)
                if comp is None:
                    return
                prov, default_mod = comp.meta["provider"], comp.effective_model

                def _add_rev_child(tc: int, mc: int, acc: _CountersAccum) -> None:
                    rid, rl = f"{tid}:reviewer:{target_sid}", f"Reviewer ({comp.meta['title']})"
                    ri = _mk_child(rid, "task_reviewer", rl, prov, default_mod, tc, mc, acc)
                    ri.parent_task_id = tid
                    task_children.append(ri)
                    if target_sid not in seen_reviewer_child_ids and acc.is_nonzero():
                        seen_reviewer_child_ids.add(target_sid)
                        all_child_items.append(ri)

                shared_count = session_task_counts.get(target_sid, 1)
                if role == "initiator" or comp.meta["surface"] == "direct_chat":
                    shared_count = max(2, shared_count)
                next_s_dt = _next_s(target_sid)
                matched_turns = [
                    tr
                    for tr in comp.turns
                    if _turn_matches_task(
                        tr, t, session_task_count=shared_count, role=role, next_start_dt=next_s_dt
                    )
                ]
                if (
                    comp.supplemented_maso
                    and role in ("worker", "reviewer")
                    and shared_count == 1
                    and comp.meta["surface"] == "workspace_session"
                ):
                    t_cnt, eff_m = (
                        max(1, len(matched_turns) or comp.turns_count),
                        default_mod or f"{prov} (default)",
                    )
                    task_turns, task_metered = task_turns + t_cnt, task_metered + t_cnt
                    mb = task_models.setdefault((prov, eff_m), _ModelBucket(eff_m, prov))
                    mb.turns += t_cnt
                    if role == "reviewer":
                        for a in (reviewer_accum, child_accum, mb.child_usage):
                            a.add_accum(comp.main_usage)
                        mb.child_calls += 1
                        _add_rev_child(t_cnt, t_cnt, comp.main_usage)
                    else:
                        worker_accum.add_accum(comp.main_usage)
                        mb.main_usage.add_accum(comp.main_usage)
                    return

                if comp.supplemented_maso and not any(tr.metered for tr in matched_turns):
                    shared_backfill_skipped = True
                    if not matched_turns:
                        task_turns += 1
                        task_unmetered += 1
                        return

                rev_turn_acc = _CountersAccum()
                rev_turns_cnt = rev_metered_cnt = 0
                for tr in matched_turns:
                    task_turns += 1
                    if not tr.metered:
                        task_unmetered += 1
                        rev_turns_cnt += 1 if role == "reviewer" else 0
                        continue
                    task_metered += 1
                    if role == "reviewer":
                        tr_tot = _sum_acc(tr.main_usage, tr.child_usage)
                        reviewer_accum.add_accum(tr_tot)
                        child_accum.add_accum(tr_tot)
                        rev_turn_acc.add_accum(tr_tot)
                        rev_turns_cnt, rev_metered_cnt = rev_turns_cnt + 1, rev_metered_cnt + 1
                    else:
                        worker_accum.add_accum(tr.main_usage)
                        child_accum.add_accum(tr.child_usage)
                    t_mod = tr.model or default_mod or f"{prov} (unspecified)"
                    m_items = (
                        list(tr.by_model.items())
                        if tr.by_model
                        else [(t_mod, (tr.main_usage, tr.child_usage))]
                    )
                    for m_name, (m_p, c_p) in m_items:
                        mb = task_models.setdefault((prov, m_name), _ModelBucket(m_name, prov))
                        if role == "reviewer":
                            mb.child_usage.add_accum(_sum_acc(m_p, c_p))
                            mb.turns, mb.child_calls = mb.turns + 1, mb.child_calls + 1
                        else:
                            cc = (
                                (1 if c_p.is_nonzero() else 0)
                                if tr.by_model
                                else len(tr.children_by_thread)
                            )
                            mb.add(m_p, c_p, child_call_count=cc)
                    if role != "reviewer":
                        for c_tid, (c_acc, c_mod) in tr.children_by_thread.items():
                            th_id, tl, tm = (
                                f"{tid}:thread:{c_tid}",
                                f"Sub-thread {c_tid[:12]}",
                                c_mod or t_mod,
                            )
                            ti = _mk_child(th_id, "native_subthread", tl, prov, tm, 1, 1, c_acc)
                            ti.parent_task_id, ti.turn_id = tid, tr.turn_id
                            task_children.append(ti)
                if role == "reviewer" and rev_turns_cnt > 0:
                    _add_rev_child(rev_turns_cnt, rev_metered_cnt, rev_turn_acc)

            for s_id, s_role in ([(worker_sid, "worker")] if worker_sid else []) + [
                (r_sid, "reviewer") for r_sid in reviewer_sids if r_sid != worker_sid
            ]:
                _attribute_session_turns(s_id, s_role)
                if s_id in computed_by_session:
                    seen_parent_tabs.add(computed_by_session[s_id].meta["chat_id"])

            exec_sid = exec_ref.get("session_id")
            if (
                isinstance(exec_sid, str)
                and exec_sid
                and exec_sid not in (worker_sid, *reviewer_sids)
            ):
                _attribute_session_turns(exec_sid, "initiator")
                if exec_sid in computed_by_session and task_ctrl == "initiator":
                    seen_parent_tabs.add(computed_by_session[exec_sid].meta["chat_id"])
            if source_tab_id:
                seen_parent_tabs.add(source_tab_id)

            end_dt = _task_end_dt(t, role="worker", next_start_dt=_next_s(worker_sid))
            w_cid = (
                computed_by_session[worker_sid].meta["chat_id"]
                if worker_sid and worker_sid in computed_by_session
                else None
            )
            for p_tab_id in seen_parent_tabs:
                src_only = bool(
                    p_tab_id == source_tab_id and task_ctrl != "initiator" and w_cid != p_tab_id
                )
                for sub in subagents_by_parent_tab.get(p_tab_id, []):
                    sub_tid, sub_ptask = sub.get("tab_id"), sub.get("parent_task_id")
                    bad_pt = (isinstance(sub_ptask, str) and sub_ptask and sub_ptask != tid) or (
                        src_only and sub_ptask != tid
                    )
                    if not isinstance(sub_tid, str) or not sub_tid or bad_pt:
                        continue
                    sub_ca = _parse_iso_dt(_opt_s(sub.get("created_at")))
                    if (
                        sub_ca
                        and t_start_dt
                        and (sub_ca < t_start_dt or (end_dt and sub_ca > end_dt))
                    ):
                        continue
                    sub_comp = computed_by_session.get(
                        chat_id_to_session_id.get(sub_tid, f"terminal-tab-{sub_tid}")
                    )
                    if sub_comp and (sub_comp.turns_count > 0 or sub_comp.main_usage.is_nonzero()):
                        si = f"{tid}:subagent:{sub_tid}"
                        dt_t, dt_m, dt_u = _merge_sub(
                            sub_comp, child_accum, task_children, task_models, si, p_tab_id, tid
                        )
                        task_turns, task_metered, task_unmetered = (
                            task_turns + dt_t,
                            task_metered + dt_m,
                            task_unmetered + dt_u,
                        )

            u_keys = ("completed_at", "reviewed_at", "updated_at", "started_at", "created_at")
            u_at = next((_opt_s(t.get(k)) for k in u_keys if t.get(k)), None)
            _skip_msg = "Shared session has only session-level MASO totals without per-turn timestamps; cannot split per task."
            def_note = _coverage_note("workspace", task_turns, task_metered, task_unmetered)
            t_note = _skip_msg if (shared_backfill_skipped and task_metered == 0) else def_note
            t_cov = _coverage_for_counts(task_turns, task_metered)
            t_tot = _sum_acc(worker_accum, child_accum).to_model()
            td: Dict[str, Any] = dict(task_id=tid, workspace_id=ws_id, workspace_name=ws_name)
            td.update(title=str(t.get("title") or tid[:8]), status=str(t.get("status") or "todo"))
            td.update(
                task_mode=str(t.get("task_mode") or "direct"),
                session_id=worker_sid,
                updated_at=u_at,
            )
            td.update(review_session_id=reviewer_sid, source_tab_id=source_tab_id, turns=task_turns)
            td.update(metered_turns=task_metered, unmetered_turns=task_unmetered, coverage=t_cov)
            td.update(coverage_note=t_note, usage=t_tot, worker_usage=worker_accum.to_model())
            td.update(reviewer_usage=reviewer_accum.to_model(), child_usage=child_accum.to_model())
            td.update(
                child_count=len(task_children),
                children=task_children,
                by_model=_sort_models(task_models),
            )
            task_summaries.append(_tu.TaskTokenUsageSummary(**td))

    for sid, comp in computed_by_session.items():
        if comp.meta.get("role") == "reviewer" and sid not in seen_reviewer_child_ids:
            rev_tot = _sum_acc(comp.main_usage, comp.native_child_usage)
            if rev_tot.is_nonzero() or comp.turns_count > 0:
                seen_reviewer_child_ids.add(sid)
                rl, rp, rm = (
                    f"Reviewer ({comp.meta['title']})",
                    comp.meta["provider"],
                    comp.effective_model,
                )
                st, smt = comp.turns_count, comp.metered_turns
                all_child_items.append(
                    _mk_child(f"reviewer:{sid}", "task_reviewer", rl, rp, rm, st, smt, rev_tot)
                )

    task_summaries.sort(
        key=lambda t: (t.usage.total, t.usage.gross_total, t.updated_at or ""), reverse=True
    )
    provider_list: List[_tu.ProviderCoverageSummary] = []
    for prov, p_sum in provider_stats.items():
        p_sum.usage = provider_accum.get(prov, _CountersAccum()).to_model()
        p_sum.coverage = _coverage_for_counts(p_sum.turns, p_sum.metered_turns)
        provider_list.append(p_sum)
    provider_list.sort(key=lambda p: (p.usage.total, p.turns), reverse=True)
    model_list = _sort_models(global_model_buckets)
    all_child_items.sort(key=lambda c: (c.usage.total, c.usage.gross_total, c.turns), reverse=True)
    g_tot = _sum_acc(global_main_accum, global_child_accum).to_model()
    g_cov = _coverage_for_counts(global_turns, global_metered_turns)
    rd: Dict[str, Any] = dict(
        as_of=datetime.now(timezone.utc).isoformat(), totals=g_tot, coverage=g_cov
    )
    rd.update(main_totals=global_main_accum.to_model(), child_totals=global_child_accum.to_model())
    rd.update(
        total_chats=len(chat_summaries), total_tasks=len(task_summaries), total_turns=global_turns
    )
    rd.update(metered_turns=global_metered_turns, unmetered_turns=global_unmetered_turns)
    rd.update(by_provider=provider_list, by_model=model_list, by_chat=chat_summaries)
    rd.update(by_task=task_summaries, child_agents=all_child_items)
    return _tu.TokenUsageResponse(**rd)
