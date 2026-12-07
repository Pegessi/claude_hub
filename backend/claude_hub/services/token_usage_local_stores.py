"""Local provider store (Codex, MASO, Cursor) enrichment helpers for token usage."""

from __future__ import annotations

import json
import os
import re
import time
from datetime import date, datetime, timezone, tzinfo
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ..models.agent_stream import normalize_provider_usage
from . import token_usage_enrichment as _enr
from .token_usage_helpers import (
    _REPORT_SID_RE,
    _TAB_ID_RE,
    _attach_child_to_turns_by_date,
    _clone_claude_turn,
    _CountersAccum,
    _distribute_to_turns,
    _match_unreferenced_maso_sessions,
    _min_accum,
    _parse_iso_dt,
    _read_maso_index_header,
    _scale_accum,
    _StreamUsageData,
    _sum_acc,
    _turn_local_date,
    _TurnUsageRecord,
)


def _index_codex_jsonls() -> Dict[str, Path]:
    if not _enr._is_matching_home_scope():
        return {}
    if (
        time.monotonic() - _enr._CODEX_JSONL_INDEX_CACHE[0] >= 15.0
        or not _enr._CODEX_JSONL_INDEX_CACHE[1]
    ):
        _enr.compute_local_enrichment_fingerprint()
    return _enr._CODEX_JSONL_INDEX_CACHE[1]


_OptS = Optional[str]
_CodexFileDetails = Tuple[_OptS, _OptS, _OptS, _OptS, _OptS, Optional[Dict[str, Any]], List[Any]]


def _read_codex_file_details(codex_sid: str) -> _CodexFileDetails:
    by_sid = _index_codex_jsonls()
    jf = by_sid.get(codex_sid)
    if jf is None or not jf.is_file():
        return None, None, None, None, None, None, []
    try:
        mtime_ns, sz, crc = _enr._file_sig(jf)
    except OSError:
        return None, None, None, None, None, None, []
    cache_key = f"{jf}:{codex_sid}"
    cached = _enr._CODEX_FILE_DETAILS_CACHE.get(cache_key)
    if cached is not None and cached[0] == mtime_ns and cached[1] == sz and cached[2] == crc:
        return cached[3], cached[4], cached[5], cached[6], cached[7], cached[8], cached[9]

    parent_tid = hub_tab_id = hub_sid = created_at = last_model = None
    last_u: Optional[Dict[str, Any]] = None
    event_deltas, prev_cum = [], _CountersAccum()

    try:
        raw_text = jf.read_text(encoding="utf-8", errors="replace")
        head = raw_text[:65536]
        m_tab = _TAB_ID_RE.search(head)
        if m_tab:
            hub_tab_id = m_tab.group(1)
        m_sess = _REPORT_SID_RE.search(head)
        if m_sess:
            hub_sid = m_sess.group(1)
        for ln in raw_text.splitlines():
            if not ln.strip():
                continue
            if not any(k in ln for k in ('"session_meta"', '"turn_context"', '"token_count"')):
                continue
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            ts_str = obj.get("timestamp") if isinstance(obj.get("timestamp"), str) else None
            if created_at is None and ts_str:
                created_at = ts_str
            t_type = obj.get("type")
            p = obj.get("payload")
            if not isinstance(p, dict):
                continue
            if t_type == "session_meta":
                if isinstance(p.get("timestamp"), str) and not created_at:
                    created_at = p["timestamp"]
                raw_pt = p.get("parent_thread_id")
                if not isinstance(raw_pt, str) or not raw_pt:
                    src_d = p.get("source")
                    sub_d = src_d.get("subagent") if isinstance(src_d, dict) else None
                    sp_d = sub_d.get("thread_spawn") if isinstance(sub_d, dict) else None
                    raw_pt = sp_d.get("parent_thread_id") if isinstance(sp_d, dict) else None
                if isinstance(raw_pt, str) and raw_pt.strip():
                    parent_tid = raw_pt.strip()
            elif t_type == "turn_context":
                if isinstance(p.get("model"), str) and p["model"].strip():
                    last_model = p["model"].strip()
            elif t_type == "event_msg" and p.get("type") == "token_count":
                u_norm = normalize_provider_usage(p, "codex", prefer_cumulative=True)
                if u_norm is not None:
                    if last_model and "model" not in u_norm:
                        u_norm = {**u_norm, "model": last_model}
                    last_u = u_norm
                    cur_cum = _CountersAccum()
                    cur_cum.add_dict(u_norm, source="codex")
                    if cur_cum.gross_total < prev_cum.gross_total:
                        delta = cur_cum
                    else:
                        delta = cur_cum.subtract_accum(prev_cum)
                    prev_cum = cur_cum
                    if delta.is_nonzero():
                        event_deltas.append((ts_str or created_at or "", delta, last_model))
    except Exception:
        pass

    c_val = (parent_tid, hub_tab_id, hub_sid, created_at, last_model, last_u, event_deltas)
    _enr._CODEX_FILE_DETAILS_CACHE[cache_key] = (mtime_ns, sz, crc, *c_val)
    _enr._CODEX_SESSION_USAGE_CACHE[codex_sid] = (mtime_ns, sz, crc, last_u)
    return parent_tid, hub_tab_id, hub_sid, created_at, last_model, last_u, event_deltas


def _build_codex_children_by_parent() -> Dict[str, List[str]]:
    by_sid = _index_codex_jsonls()
    direct_parent: Dict[str, str] = {}
    for c_sid in by_sid:
        p_tid, _, _, _, _, _, _ = _read_codex_file_details(c_sid)
        if p_tid and p_tid != c_sid:
            direct_parent[c_sid] = p_tid
    children_by_root: Dict[str, List[str]] = {}
    for c_sid, p_tid in direct_parent.items():
        curr = p_tid
        seen: Set[str] = {c_sid}
        while curr in direct_parent and curr not in seen:
            seen.add(curr)
            curr = direct_parent[curr]
        children_by_root.setdefault(curr, []).append(c_sid)
    return children_by_root


_MASO_PA_RE = re.compile(rb'"parent_agent_id":\s*"([^"]*)"')
_MASO_FF_RE = re.compile(rb'"forked_from":\s*"([^"]*)"')
_MASO_CA_RE = re.compile(rb'"created_at":\s*([0-9]{9,12}(?:\.[0-9]+)?)')
_MASO_UP_RE = re.compile(rb'"updated_at":\s*([0-9]{9,12}(?:\.[0-9]+)?)')
_MASO_MOD_RE = re.compile(rb'"model":\s*"([^"]+)"')
_MASO_PT_RE = re.compile(rb'"prompt_tokens":\s*(\d+)')
_MASO_CT_RE = re.compile(rb'"completion_tokens":\s*(\d+)')
_MASO_RT_RE = re.compile(rb'"reasoning_tokens":\s*(\d+)')
_MASO_CACH_RE = re.compile(rb'"cached_tokens":\s*(\d+)')
_MASO_CW_RE = re.compile(rb'"cache_(?:write|creation_input)_tokens":\s*(\d+)')
_MASO_MSG_HDR_RE = re.compile(
    rb'"id":\s*"([A-Za-z0-9_-]{8,64})",\s*(?:"origin_model_alias":\s*(?:null|"[^"]*"),\s*)?"role":\s*"assistant"'
)


_MasoMetaMap = Dict[
    str, Tuple[int, int, Optional[str], Optional[str], float, float, Optional[str], int]
]


def _index_maso_sessions_meta() -> _MasoMetaMap:
    if not _enr._is_matching_home_scope() or not (Path.home() / ".maso" / "sessions").is_dir():
        return {}
    s_root = Path.home() / ".maso" / "sessions"
    prev_mtime, prev_cnt, prev_map = _enr._MASO_META_INDEX_CACHE
    try:
        root_mtime = s_root.stat().st_mtime_ns
        with os.scandir(s_root) as it:
            dirs = [e for e in it if e.is_dir(follow_symlinks=False)]
    except OSError:
        return prev_map
    now_ns = time.time_ns()
    fast_reuse = (
        len(dirs) > 250
        and root_mtime == prev_mtime
        and len(dirs) == prev_cnt
        and len(prev_map) >= len(dirs) - 2
    )
    new_map: _MasoMetaMap = {}
    for d_ent in dirs:
        sid = d_ent.name
        if fast_reuse and sid in prev_map:
            try:
                if now_ns - d_ent.stat(follow_symlinks=False).st_mtime_ns > 3_600_000_000_000:
                    new_map[sid] = prev_map[sid]
                    continue
            except OSError:
                pass
        mp = Path(d_ent.path) / "index.meta.json"
        idx_p = Path(d_ent.path) / "index.json"
        target_p = mp if mp.is_file() else (idx_p if idx_p.is_file() else None)
        if target_p is None:
            continue
        try:
            tst = target_p.stat()
            m_ns, m_sz = tst.st_mtime_ns, tst.st_size
            idx_sz = idx_p.stat().st_size if (target_p == mp and idx_p.is_file()) else m_sz
        except OSError:
            continue
        prev_ent = prev_map.get(sid)
        if prev_ent is not None and prev_ent[0] == m_ns and prev_ent[1] == m_sz:
            new_map[sid] = prev_ent
            continue
        try:
            with target_p.open("rb") as f:
                hdr = f.read(1024)
        except OSError:
            continue
        m_pa, m_ff, m_ca, m_up, m_md = (
            _MASO_PA_RE.search(hdr),
            _MASO_FF_RE.search(hdr),
            _MASO_CA_RE.search(hdr),
            _MASO_UP_RE.search(hdr),
            _MASO_MOD_RE.search(hdr),
        )
        pa = m_pa.group(1).decode("utf-8", errors="replace").strip() if m_pa else None
        ff = m_ff.group(1).decode("utf-8", errors="replace").strip() if m_ff else None
        ca = float(m_ca.group(1)) if m_ca else (0.0 if target_p == mp else tst.st_mtime)
        up = float(m_up.group(1)) if m_up else ca
        md = m_md.group(1).decode("utf-8", errors="replace").strip() if m_md else None
        new_map[sid] = (m_ns, m_sz, pa or None, ff or None, ca, up, md or None, idx_sz)

    _enr._MASO_META_INDEX_CACHE = (root_mtime, len(dirs), new_map)
    return new_map


def _parse_maso_file_messages(fp: Path) -> List[Tuple[str, float, Optional[str], _CountersAccum]]:
    try:
        st = fp.stat()
        mtime_ns, sz = st.st_mtime_ns, st.st_size
    except OSError:
        return []
    key = str(fp)
    cached = _enr._MASO_FILE_MESSAGES_CACHE.get(key)
    if cached is not None and cached[0] == mtime_ns and cached[1] == sz:
        return cached[2]

    try:
        raw = fp.read_bytes()
    except OSError:
        return []
    out_by_id: Dict[str, Tuple[str, float, Optional[str], _CountersAccum]] = {}
    order: List[str] = []
    pos = 0
    prev_end = 0
    needle = b'"usage":'
    n = len(raw)
    while True:
        idx = raw.find(needle, pos)
        if idx < 0:
            break
        u_start = raw.find(b"{", idx + 8)
        if u_start < 0 or u_start > idx + 15:
            pos = idx + 8
            continue
        u_end = raw.find(b"}", u_start)
        if u_end < 0:
            break
        if raw.find(b"{", u_start + 1, u_end) >= 0:
            depth = 0
            scan = u_start
            while scan < n:
                b = raw[scan]
                if b == 123:
                    depth += 1
                elif b == 125:
                    depth -= 1
                    if depth == 0:
                        u_end = scan
                        break
                scan += 1
        u_slice = raw[u_start : u_end + 1]
        m_pt = _MASO_PT_RE.search(u_slice)
        m_ct = _MASO_CT_RE.search(u_slice)
        pt = int(m_pt.group(1)) if m_pt else 0
        ct = int(m_ct.group(1)) if m_ct else 0
        if pt > 0 or ct > 0:
            ex_idx = raw.rfind(b'"extra": {', prev_end, idx)
            if ex_idx < 0:
                ex_idx = raw.rfind(b'"extra":{', prev_end, idx)
            ex_start = ex_idx if ex_idx >= 0 else max(prev_end, idx - 512)
            mid, msg_start, r_pos = None, max(prev_end, ex_start - 180), ex_start
            while r_pos > prev_end:
                r_idx = raw.rfind(b'"role": "assistant"', prev_end, r_pos)
                if r_idx < 0:
                    r_idx = raw.rfind(b'"role":"assistant"', prev_end, r_pos)
                if r_idx < 0:
                    break
                m_hdr = _MASO_MSG_HDR_RE.search(raw[max(prev_end, r_idx - 220) : r_idx + 25])
                if m_hdr:
                    mid, msg_start = m_hdr.group(1).decode("utf-8", errors="replace"), r_idx
                    break
                r_pos = r_idx
            top_hdr = raw[msg_start : min(idx, ex_start + 400)]
            bot_hdr = raw[max(ex_start, idx - 220) : idx]
            ca_hits = _MASO_CA_RE.findall(top_hdr) or _MASO_CA_RE.findall(bot_hdr)
            if ca_hits:
                ca_ts = float(ca_hits[-1])
                m_rt, m_ca, m_cw = (
                    _MASO_RT_RE.search(u_slice),
                    _MASO_CACH_RE.search(u_slice),
                    _MASO_CW_RE.search(u_slice),
                )
                rt, cach, cw = (
                    (int(m_rt.group(1)) if m_rt else 0),
                    min(pt, int(m_ca.group(1)) if m_ca else 0),
                    (int(m_cw.group(1)) if m_cw else 0),
                )
                unc = max(0, pt - cach)
                acc = _CountersAccum(pt, unc, cach, cw, ct, rt, unc + ct, pt + ct)
                m_mod = _MASO_MOD_RE.search(top_hdr)
                mod = m_mod.group(1).decode("utf-8", errors="replace").strip() if m_mod else None
                mkey = mid or f"{ca_ts}:{pt}:{ct}"
                prev = out_by_id.get(mkey)
                if prev is None:
                    order.append(mkey)
                    out_by_id[mkey] = (mkey, ca_ts, mod, acc)
                elif acc.gross_total >= prev[3].gross_total:
                    out_by_id[mkey] = (mkey, ca_ts, mod or prev[2], acc)
        prev_end = u_end + 1
        pos = u_end + 1

    res = [out_by_id[k] for k in order]
    _enr._MASO_FILE_MESSAGES_CACHE[key] = (mtime_ns, sz, res)
    return res


def _read_maso_session_messages(
    asid: str,
    *,
    min_ts: float = 0.0,
    exclude_mids: Optional[Set[str]] = None,
) -> List[Tuple[str, float, Optional[str], _CountersAccum]]:
    s_dir = Path.home() / ".maso" / "sessions" / asid
    if not s_dir.is_dir():
        return []
    files = sorted(
        (f for f in s_dir.glob("archive.*.json") if not f.name.endswith(".meta.json")),
        key=lambda p: int(p.name.split(".")[1]) if p.name.split(".")[1].isdigit() else 0,
    )
    idx_p = s_dir / "index.json"
    if idx_p.is_file():
        files.append(idx_p)
    by_id: Dict[str, Tuple[str, float, Optional[str], _CountersAccum]] = {}
    order: List[str] = []
    for fp in files:
        if min_ts > 0 and fp.name.startswith("archive."):
            try:
                if fp.stat().st_mtime < min_ts - 1.0:
                    continue
            except OSError:
                continue
        for mkey, ca_ts, mod, acc in _parse_maso_file_messages(fp):
            if exclude_mids and mkey in exclude_mids:
                continue
            if min_ts > 0 and ca_ts < min_ts:
                continue
            prev = by_id.get(mkey)
            if prev is None:
                order.append(mkey)
                by_id[mkey] = (mkey, ca_ts, mod, acc)
            elif acc.gross_total >= prev[3].gross_total:
                by_id[mkey] = (mkey, ca_ts, mod or prev[2], acc)
    return [by_id[k] for k in order]


def _match_unreferenced_claude_and_codex_sessions(
    session_meta: Dict[str, Dict[str, Any]],
) -> None:
    if not _enr._is_matching_home_scope():
        return
    chat_id_to_sid = {m["chat_id"]: s for s, m in session_meta.items()}
    known_claude_asids = {
        str(m["agent_session_id"])
        for m in session_meta.values()
        if m.get("provider") == "claude" and m.get("agent_session_id")
    }
    claude_by_sid, _ = _enr._index_claude_jsonls()
    for c_asid, jf in claude_by_sid.items():
        if c_asid in known_claude_asids:
            continue
        tid, r_sid = _enr._read_claude_file_header(jf)
        target_sid = (
            r_sid
            if (r_sid and r_sid in session_meta)
            else (chat_id_to_sid.get(tid) if tid else None)
        )
        if target_sid and session_meta[target_sid].get("provider") == "claude":
            if not session_meta[target_sid].get("agent_session_id"):
                session_meta[target_sid]["agent_session_id"] = c_asid
                known_claude_asids.add(c_asid)

    known_codex_asids = {
        str(m["agent_session_id"])
        for m in session_meta.values()
        if m.get("provider") == "codex" and m.get("agent_session_id")
    }
    codex_by_sid = _index_codex_jsonls()
    for x_asid in codex_by_sid:
        if x_asid in known_codex_asids:
            continue
        p_tid, tid, r_sid, _, _, _, _ = _read_codex_file_details(x_asid)
        if p_tid:
            continue
        target_sid = (
            r_sid
            if (r_sid and r_sid in session_meta)
            else (chat_id_to_sid.get(tid) if tid else None)
        )
        if target_sid and session_meta[target_sid].get("provider") == "codex":
            cur_asid = session_meta[target_sid].get("agent_session_id")
            if not cur_asid or cur_asid not in codex_by_sid:
                session_meta[target_sid]["agent_session_id"] = x_asid
                known_codex_asids.add(x_asid)


def enrich_session_streams_and_backfill(
    session_meta: Dict[str, Dict[str, Any]],
    streams_by_session: Dict[str, _StreamUsageData],
    maso_session_usage: Dict[str, Dict[str, Any]],
    maso_session_models: Dict[str, str],
    maso_session_dates: Dict[str, str],
    target_tz: tzinfo,
) -> Tuple[Dict[str, _StreamUsageData], Dict[str, Tuple[_CountersAccum, str, Optional[Any], bool]]]:
    """Enrich per-session turns with MASO, Cursor, Claude, and Codex usage without mutating cached streams."""
    enriched_streams: Dict[str, _StreamUsageData] = dict(streams_by_session)
    maso_backfill_by_sid: Dict[str, Tuple[_CountersAccum, str, Optional[Any], bool]] = {}

    # Merge local ~/.maso/token_usage.json & index.meta.json when in matching home scope
    eff_maso_usage: Dict[str, Dict[str, Any]] = dict(maso_session_usage)
    eff_maso_models: Dict[str, str] = dict(maso_session_models)
    local_tu_usage, local_tu_models = _enr._load_local_maso_token_usage()
    maso_meta_index = _index_maso_sessions_meta()
    for m_sid, m_u in local_tu_usage.items():
        prev_u = eff_maso_usage.get(m_sid)
        if prev_u is None or int(m_u.get("total", 0)) > int(prev_u.get("total", 0)):
            eff_maso_usage[m_sid] = dict(m_u)
    for m_sid, m_mod in local_tu_models.items():
        eff_maso_models.setdefault(m_sid, m_mod)
    for m_sid, m_info in maso_meta_index.items():
        m_up, meta_mod = m_info[5], m_info[6]
        if meta_mod:
            eff_maso_models.setdefault(m_sid, meta_mod)
        if m_sid in eff_maso_usage and m_up > 0 and "updated_at" not in eff_maso_usage[m_sid]:
            eff_maso_usage[m_sid] = {
                **eff_maso_usage[m_sid],
                "updated_at": datetime.fromtimestamp(m_up, tz=timezone.utc).isoformat(),
            }

    _match_unreferenced_claude_and_codex_sessions(session_meta)
    rotated_by_sid = _match_unreferenced_maso_sessions(
        session_meta, enriched_streams, eff_maso_usage, eff_maso_models
    )

    _k_asids = lambda p: {
        str(m["agent_session_id"])
        for m in session_meta.values()
        if m.get("provider") == p and m.get("agent_session_id")
    }
    known_maso_asids = _k_asids("maso")
    root_maso_asids = known_maso_asids | {r[0] for rl in rotated_by_sid.values() for r in rl}
    maso_task_children: Dict[str, List[Tuple[str, List[str]]]] = {}
    maso_fork_children: Dict[str, List[Tuple[str, List[str]]]] = {}
    for c_sid, (_mns, _msz, pa, ff, _ca, _up, _md, _isz) in maso_meta_index.items():
        if c_sid in root_maso_asids or not (pa or ff):
            continue
        curr = c_sid
        chain: List[str] = []
        seen_c: Set[str] = {c_sid}
        has_fork = False
        while True:
            c_ent = maso_meta_index.get(curr)
            if c_ent is None:
                break
            c_pa, c_ff = c_ent[2], c_ent[3]
            nxt = c_pa or c_ff
            if not c_pa and c_ff:
                has_fork = True
            if not nxt or nxt == curr or nxt in seen_c:
                break
            seen_c.add(nxt)
            chain.append(nxt)
            curr = nxt
            if curr in root_maso_asids:
                break
        if chain:
            target_map = maso_fork_children if has_fork else maso_task_children
            target_map.setdefault(curr, []).append((c_sid, chain))

    cursor_children_by_parent, known_cursor_asids = (
        _enr._build_cursor_children_by_parent(),
        _k_asids("cursor"),
    )
    codex_children_by_parent, known_codex_asids = _build_codex_children_by_parent(), _k_asids(
        "codex"
    )

    for sid, meta in session_meta.items():
        prov = meta["provider"]
        agent_sid = meta.get("agent_session_id")
        sd = enriched_streams.get(sid) or enriched_streams.get(f"terminal-tab-{meta['chat_id']}")
        raw_turns = list(sd.turns) if sd else []

        if prov == "maso" and (
            (
                isinstance(agent_sid, str)
                and (agent_sid in eff_maso_usage or agent_sid in maso_meta_index)
            )
            or sid in rotated_by_sid
        ):
            eff_model = meta["model"] or next((tr.model for tr in raw_turns if tr.model), None)
            rot_list = rotated_by_sid.get(sid, [])
            task_cids = maso_task_children.get(agent_sid, []) if isinstance(agent_sid, str) else []
            fork_cids = maso_fork_children.get(agent_sid, []) if isinstance(agent_sid, str) else []

            mids_cache: Dict[str, Set[str]] = {}
            _ts_to_d = lambda ts: (
                datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(target_tz).date()
                if ts
                else None
            )

            def _anc_mids(chain: List[str]) -> Set[str]:
                out_m: Set[str] = set()
                for a_id in chain:
                    if a_id not in mids_cache:
                        mids_cache[a_id] = {m[0] for m in _read_maso_session_messages(a_id) if m[0]}
                    out_m.update(mids_cache[a_id])
                return out_m

            def _group_msgs_dated(
                msgs: List[Tuple[str, float, Optional[str], _CountersAccum]], fb_mod: str
            ) -> Tuple[
                _CountersAccum,
                List[Tuple[Optional[date], _CountersAccum, Optional[float], Optional[str]]],
            ]:
                tot_a = _CountersAccum()
                by_d: Dict[
                    Optional[date], Tuple[_CountersAccum, Optional[float], Optional[str]]
                ] = {}
                for _, m_ts, m_md, m_a in msgs:
                    tot_a.add_accum(m_a)
                    d_k = _ts_to_d(m_ts)
                    pr_a, pr_ts, pr_md = by_d.get(d_k, (_CountersAccum(), None, None))
                    by_d[d_k] = (
                        _sum_acc(pr_a, m_a),
                        max(pr_ts, m_ts) if (pr_ts and m_ts) else (m_ts or pr_ts),
                        m_md or pr_md or fb_mod,
                    )
                return tot_a, [(dk, v[0], v[1], v[2]) for dk, v in by_d.items()]

            def _collect_children_dated(
                t_cids: List[Tuple[str, List[str]]],
                f_cids: List[Tuple[str, List[str]]],
                p_own: _CountersAccum,
                by_s: _CountersAccum,
                fb_mod: str,
            ) -> Tuple[_CountersAccum, List[Tuple[str, _CountersAccum, List[Any]]]]:
                c_dated: List[Tuple[str, _CountersAccum, List[Any]]] = []
                if t_cids:
                    sum_c = _CountersAccum()
                    for cid, c_chain in t_cids:
                        c_inf = maso_meta_index.get(cid)
                        c_ca = c_inf[4] if c_inf else 0.0
                        c_mod = eff_maso_models.get(cid) or (c_inf[6] if c_inf else None) or fb_mod
                        c_acc, c_dl = _group_msgs_dated(
                            _read_maso_session_messages(
                                cid, min_ts=c_ca - 0.001, exclude_mids=_anc_mids(c_chain)
                            ),
                            c_mod,
                        )
                        if c_acc.is_nonzero():
                            sum_c.add_accum(c_acc)
                            c_dated.append((cid, c_acc, c_dl))
                    if not sum_c.is_nonzero() and by_s.gross_total > p_own.gross_total:
                        tot_tc = by_s.subtract_accum(p_own)
                        w_l = [
                            max(1, maso_meta_index[c][7] if c in maso_meta_index else 1)
                            for c, _ in t_cids
                        ]
                        w_s, rem_t = float(sum(w_l)), tot_tc
                        for p_i, (cid, _) in enumerate(t_cids):
                            c_p = (
                                rem_t
                                if p_i == len(t_cids) - 1
                                else _scale_accum(tot_tc, w_l[p_i] / w_s)
                            )
                            rem_t = rem_t.subtract_accum(c_p)
                            c_inf = maso_meta_index.get(cid)
                            c_ts, c_m = ((c_inf[5] or c_inf[4]) if c_inf else None), (
                                eff_maso_models.get(cid) or (c_inf[6] if c_inf else None) or fb_mod
                            )
                            if c_p.is_nonzero():
                                c_dated.append((cid, c_p, [(_ts_to_d(c_ts), c_p, c_ts, c_m)]))
                    elif by_s.gross_total > (p_own.gross_total + sum_c.gross_total):
                        p_own = _sum_acc(p_own, by_s.subtract_accum(_sum_acc(p_own, sum_c)))
                for fcid, f_chain in f_cids:
                    f_inf = maso_meta_index.get(fcid)
                    f_ca, f_up = (f_inf[4] if f_inf else 0.0), (
                        (f_inf[5] or f_inf[4]) if f_inf else None
                    )
                    f_mod = eff_maso_models.get(fcid) or (f_inf[6] if f_inf else None) or fb_mod
                    f_msgs = _read_maso_session_messages(
                        fcid, min_ts=f_ca - 0.001, exclude_mids=_anc_mids(f_chain)
                    )
                    if f_msgs:
                        f_acc, f_dl = _group_msgs_dated(f_msgs, f_mod)
                        if f_acc.is_nonzero():
                            c_dated.append((fcid, f_acc, f_dl))
                    elif fcid in eff_maso_usage:
                        f_acc = _CountersAccum()
                        f_acc.add_dict(eff_maso_usage[fcid], source="maso")
                        if f_acc.is_nonzero():
                            c_dated.append((fcid, f_acc, [(_ts_to_d(f_up), f_acc, f_up, f_mod)]))
                return p_own, c_dated

            if not rot_list and isinstance(agent_sid, str) and (task_cids or fork_cids):
                p_msgs = _read_maso_session_messages(agent_sid)
                mids_cache[agent_sid] = {m[0] for m in p_msgs if m[0]}
                p_own_acc = _sum_acc(*(m_acc for _, _, _, m_acc in p_msgs))
                resolved_mod = (
                    eff_model
                    or eff_maso_models.get(agent_sid)
                    or next((m[2] for m in reversed(p_msgs) if m[2]), None)
                    or "maso (session total)"
                )
                meta["model"] = meta["model"] or resolved_mod
                by_sess_acc = _CountersAccum()
                if agent_sid in eff_maso_usage:
                    by_sess_acc.add_dict(eff_maso_usage[agent_sid], source="maso")
                p_own_acc, children_dated = _collect_children_dated(
                    task_cids, fork_cids, p_own_acc, by_sess_acc, resolved_mod
                )

                gt_child_acc = _sum_acc(*(c_a for _, c_a, _ in children_dated))
                rec_main = _sum_acc(*(tr.main_usage for tr in raw_turns if tr.metered))
                rec_child = _sum_acc(*(tr.child_usage for tr in raw_turns if tr.metered))
                if (
                    not p_own_acc.is_nonzero()
                    and not by_sess_acc.is_nonzero()
                    and rec_main.is_nonzero()
                ):
                    p_own_acc = _sum_acc(rec_main)

                new_turns = list(raw_turns)
                turns_mod = False

                if (
                    p_own_acc.is_nonzero()
                    and rec_main.gross_total > p_own_acc.gross_total
                    and gt_child_acc.gross_total > rec_child.gross_total
                ):
                    absorbed_c = _min_accum(
                        rec_main.subtract_accum(p_own_acc),
                        gt_child_acc.subtract_accum(rec_child),
                    )
                    if absorbed_c.is_nonzero():
                        m_idxs = [
                            i
                            for i, tr in enumerate(new_turns)
                            if tr.metered and tr.main_usage.is_nonzero()
                        ]
                        rem_abs = absorbed_c
                        tot_rm = float(max(1, rec_main.gross_total))
                        for p_i, t_i in enumerate(m_idxs):
                            if not rem_abs.is_nonzero():
                                break
                            tr_o = new_turns[t_i]
                            cut = (
                                _min_accum(rem_abs, tr_o.main_usage)
                                if p_i == len(m_idxs) - 1
                                else _min_accum(
                                    _scale_accum(absorbed_c, tr_o.main_usage.gross_total / tot_rm),
                                    tr_o.main_usage,
                                )
                            )
                            rem_abs = rem_abs.subtract_accum(cut)
                            nm = tr_o.main_usage.subtract_accum(cut)
                            nbm = {
                                k: (_sum_acc(v[0]), _sum_acc(v[1]))
                                for k, v in tr_o.by_model.items()
                            }
                            rem_bm = cut
                            for bk in list(nbm.keys()):
                                if not rem_bm.is_nonzero():
                                    break
                                mp, cp = nbm[bk]
                                if mp.is_nonzero():
                                    sc = _min_accum(mp, rem_bm)
                                    nbm[bk], rem_bm = (
                                        mp.subtract_accum(sc),
                                        cp,
                                    ), rem_bm.subtract_accum(sc)
                            if nbm:
                                nm = _sum_acc(*(v[0] for v in nbm.values()))
                            new_turns[t_i] = _TurnUsageRecord(
                                tr_o.turn_id,
                                tr_o.sequence,
                                tr_o.created_at,
                                tr_o.status,
                                tr_o.provider,
                                tr_o.model,
                                nm.is_nonzero() or tr_o.child_usage.is_nonzero(),
                                nm,
                                tr_o.child_usage,
                                tr_o.children_by_thread,
                                nbm,
                                tr_o.child_message_ids,
                                tr_o.tab_id,
                            )
                        rec_main = rec_main.subtract_accum(absorbed_c.subtract_accum(rem_abs))
                        turns_mod = True

                total_headroom = _sum_acc(p_own_acc, gt_child_acc).subtract_accum(
                    _sum_acc(rec_main, rec_child)
                )
                main_delta = _min_accum(p_own_acc.subtract_accum(rec_main), total_headroom)

                if main_delta.is_nonzero():
                    _hd = lambda t: _turn_local_date(t, target_tz) is not None
                    unmet_idxs = [
                        i
                        for i, t in enumerate(new_turns)
                        if not t.metered and t.status == "completed" and _hd(t)
                    ] or [i for i, t in enumerate(new_turns) if not t.metered and _hd(t)]
                    dated_idxs = unmet_idxs or [i for i, t in enumerate(new_turns) if _hd(t)]
                    if dated_idxs:
                        new_turns = _distribute_to_turns(
                            new_turns,
                            dated_idxs,
                            main_delta,
                            "maso",
                            resolved_mod,
                            add_to_existing=not bool(unmet_idxs),
                        )
                    else:
                        p_info = maso_meta_index.get(agent_sid)
                        p_ts = (p_info[5] or p_info[4]) if p_info else None
                        p_iso = (
                            datetime.fromtimestamp(p_ts, tz=timezone.utc).isoformat()
                            if p_ts
                            else meta.get("created_at")
                        )
                        new_turns.append(
                            _TurnUsageRecord(
                                f"maso-main:{agent_sid}",
                                (new_turns[-1].sequence + 1) if new_turns else 0,
                                p_iso,
                                "completed",
                                "maso",
                                resolved_mod,
                                True,
                                main_delta,
                                _CountersAccum(),
                                {},
                                {resolved_mod: (_sum_acc(main_delta), _CountersAccum())},
                            )
                        )
                    total_headroom = total_headroom.subtract_accum(main_delta)
                    turns_mod = True

                for cid, c_tot_acc, c_d_list in children_dated:
                    if not total_headroom.is_nonzero():
                        break
                    rec_cid_tot = _CountersAccum()
                    rec_cid_by_date: Dict[Optional[date], _CountersAccum] = {}
                    for tr in new_turns:
                        if cid in tr.children_by_thread:
                            cu = tr.children_by_thread[cid][0]
                            rec_cid_tot.add_accum(cu)
                            dk = _turn_local_date(tr, target_tz)
                            rec_cid_by_date.setdefault(dk, _CountersAccum()).add_accum(cu)
                    cid_missing = _min_accum(c_tot_acc.subtract_accum(rec_cid_tot), total_headroom)
                    if not cid_missing.is_nonzero():
                        continue
                    rem_cid = cid_missing
                    for d_k, day_gt, day_ts, day_mod in c_d_list:
                        if not rem_cid.is_nonzero():
                            break
                        day_rec = rec_cid_by_date.get(d_k, _CountersAccum())
                        day_delta = _min_accum(day_gt.subtract_accum(day_rec), rem_cid)
                        if day_delta.is_nonzero():
                            _attach_child_to_turns_by_date(
                                new_turns,
                                cid,
                                day_delta,
                                day_ts,
                                day_mod,
                                "maso",
                                resolved_mod,
                                target_tz,
                            )
                            rem_cid, total_headroom, turns_mod = (
                                rem_cid.subtract_accum(day_delta),
                                total_headroom.subtract_accum(day_delta),
                                True,
                            )
                    if rem_cid.is_nonzero() and c_d_list:
                        _, _, l_ts, l_mod = c_d_list[-1]
                        _attach_child_to_turns_by_date(
                            new_turns, cid, rem_cid, l_ts, l_mod, "maso", resolved_mod, target_tz
                        )
                        total_headroom, turns_mod = total_headroom.subtract_accum(rem_cid), True

                if turns_mod:
                    l_ca = (
                        new_turns[-1].created_at
                        if new_turns
                        else (sd.last_created_at if sd else None)
                    )
                    enriched_streams[sid] = _StreamUsageData(
                        sd.stream_name if sd else sid, sid, new_turns, l_ca
                    )
                    meta["supplemented_maso"] = True

            elif not rot_list and isinstance(agent_sid, str) and agent_sid in eff_maso_usage:
                rec_main = _sum_acc(*(tr.main_usage for tr in raw_turns if tr.metered))
                rec_child = _sum_acc(*(tr.child_usage for tr in raw_turns if tr.metered))
                maso_tot_dict = eff_maso_usage[agent_sid]
                maso_tot_acc = _CountersAccum()
                maso_tot_acc.add_dict(maso_tot_dict, source="maso")
                recorded_tot = _sum_acc(rec_main, rec_child)
                delta_acc = maso_tot_acc.subtract_accum(recorded_tot)
                if delta_acc.is_nonzero():
                    resolved_mod = (
                        eff_model
                        or eff_maso_models.get(agent_sid)
                        or str(maso_tot_dict.get("model") or "maso (session total)")
                    )
                    meta["model"] = meta["model"] or resolved_mod
                    _hd = lambda t: _turn_local_date(t, target_tz) is not None
                    unmetered_idxs = [
                        i
                        for i, t in enumerate(raw_turns)
                        if not t.metered and t.status == "completed" and _hd(t)
                    ] or [i for i, t in enumerate(raw_turns) if not t.metered and _hd(t)]
                    dated_comp_idxs = [
                        i for i, t in enumerate(raw_turns) if t.status == "completed" and _hd(t)
                    ] or [i for i, t in enumerate(raw_turns) if _hd(t)]
                    if unmetered_idxs:
                        new_turns = _distribute_to_turns(
                            raw_turns, unmetered_idxs, delta_acc, "maso", resolved_mod
                        )
                        enriched_streams[sid] = _StreamUsageData(
                            sd.stream_name if sd else sid,
                            sid,
                            new_turns,
                            sd.last_created_at if sd else None,
                        )
                        meta["supplemented_maso"] = True
                    elif dated_comp_idxs:
                        weights = [
                            max(
                                1,
                                raw_turns[i].main_usage.gross_total
                                + raw_turns[i].child_usage.gross_total,
                            )
                            for i in dated_comp_idxs
                        ]
                        new_turns = _distribute_to_turns(
                            raw_turns,
                            dated_comp_idxs,
                            delta_acc,
                            "maso",
                            resolved_mod,
                            add_to_existing=True,
                            weights=weights,
                        )
                        enriched_streams[sid] = _StreamUsageData(
                            sd.stream_name if sd else sid,
                            sid,
                            new_turns,
                            sd.last_created_at if sd else None,
                        )
                        meta["supplemented_maso"] = True
                    else:
                        ts_cands = (
                            *(
                                maso_tot_dict.get(k)
                                for k in ("date", "day", "timestamp", "updated_at")
                            ),
                            maso_session_dates.get(agent_sid),
                            meta.get("created_at"),
                        )
                        bf_dt = next(
                            (
                                _parse_iso_dt(r)
                                for r in ts_cands
                                if isinstance(r, str) and r.strip() and _parse_iso_dt(r)
                            ),
                            None,
                        )
                        bf_date = bf_dt.astimezone(target_tz).date() if bf_dt else None
                        maso_backfill_by_sid[sid] = (
                            delta_acc,
                            resolved_mod,
                            bf_date,
                            recorded_tot.total == 0,
                        )
            elif rot_list:
                segments: List[Tuple[str, Dict[str, Any], Optional[float], Optional[str]]] = list(
                    rot_list
                )
                if isinstance(agent_sid, str) and (
                    agent_sid in eff_maso_usage
                    or agent_sid in maso_meta_index
                    or task_cids
                    or fork_cids
                ):
                    act_u = eff_maso_usage.get(agent_sid) or {}
                    _, _, act_ts, act_idx_mod = _read_maso_index_header(agent_sid)
                    if act_ts is None:
                        for r_ts in (
                            act_u.get("updated_at"),
                            act_u.get("timestamp"),
                            maso_session_dates.get(agent_sid),
                        ):
                            dt = (
                                _parse_iso_dt(r_ts)
                                if isinstance(r_ts, str) and r_ts.strip()
                                else None
                            )
                            if dt is not None:
                                act_ts = dt.timestamp()
                                break
                    act_mod = (
                        eff_model
                        or eff_maso_models.get(agent_sid)
                        or (act_u.get("model") if isinstance(act_u.get("model"), str) else None)
                        or act_idx_mod
                    )
                    segments.append((agent_sid, act_u, act_ts, act_mod))

                segments.sort(key=lambda x: x[2] if x[2] is not None else float("inf"))
                cur_turns = list(raw_turns)
                assigned_turn_idxs: Set[int] = set()
                seg_assignments: List[
                    Tuple[str, _CountersAccum, Optional[float], str, List[int]]
                ] = []
                for seg_idx, (seg_asid, seg_u, seg_ts, seg_mod) in enumerate(segments):
                    s_acc = _CountersAccum()
                    s_acc.add_dict(seg_u, source="maso")
                    if (
                        not s_acc.is_nonzero()
                        and seg_asid not in maso_task_children
                        and seg_asid not in maso_fork_children
                    ):
                        continue
                    s_m = seg_mod or eff_model or "maso (session total)"
                    meta["model"] = meta.get("model") or s_m
                    is_last_seg = seg_idx == len(segments) - 1
                    seg_dt = (
                        datetime.fromtimestamp(seg_ts, tz=timezone.utc).astimezone(target_tz).date()
                        if seg_ts is not None
                        else None
                    )
                    matched_idxs: List[int] = []
                    for i, tr in enumerate(cur_turns):
                        if i in assigned_turn_idxs:
                            continue
                        tr_dt = _parse_iso_dt(tr.created_at)
                        tr_ts = tr_dt.timestamp() if tr_dt is not None else None
                        if is_last_seg:
                            matched_idxs.append(i)
                        elif seg_ts is not None and tr_ts is not None and tr_ts <= seg_ts + 5.0:
                            matched_idxs.append(i)
                        elif seg_dt is not None and _turn_local_date(tr, target_tz) == seg_dt:
                            next_has_same_day = any(
                                nx_ts is not None
                                and datetime.fromtimestamp(nx_ts, tz=timezone.utc)
                                .astimezone(target_tz)
                                .date()
                                == seg_dt
                                for _, _, nx_ts, _ in segments[seg_idx + 1 :]
                            )
                            if not next_has_same_day:
                                matched_idxs.append(i)
                    assigned_turn_idxs.update(matched_idxs)
                    seg_assignments.append((seg_asid, s_acc, seg_ts, s_m, matched_idxs))

                next_seq = (cur_turns[-1].sequence + 1) if cur_turns else 0
                for seg_asid, s_acc, seg_ts, s_m, matched_idxs in seg_assignments:
                    seg_t_cids, seg_f_cids = maso_task_children.get(
                        seg_asid, []
                    ), maso_fork_children.get(seg_asid, [])
                    seg_rec_m = _sum_acc(
                        *(cur_turns[i].main_usage for i in matched_idxs if cur_turns[i].metered)
                    )
                    seg_rec_c = _sum_acc(
                        *(cur_turns[i].child_usage for i in matched_idxs if cur_turns[i].metered)
                    )
                    seg_rec = _sum_acc(seg_rec_m, seg_rec_c)
                    seg_c_dated: List[Tuple[str, _CountersAccum, List[Any]]] = []
                    if seg_t_cids or seg_f_cids:
                        sp_msgs = _read_maso_session_messages(seg_asid)
                        mids_cache[seg_asid] = {m[0] for m in sp_msgs if m[0]}
                        sp_own = _sum_acc(*(ma for _, _, _, ma in sp_msgs))
                        sp_own, seg_c_dated = _collect_children_dated(
                            seg_t_cids, seg_f_cids, sp_own, s_acc, s_m
                        )
                        if (
                            not sp_own.is_nonzero()
                            and not s_acc.is_nonzero()
                            and seg_rec_m.is_nonzero()
                        ):
                            sp_own = _sum_acc(seg_rec_m)
                        seg_gt_c = _sum_acc(*(ca for _, ca, _ in seg_c_dated))
                        seg_head = _sum_acc(sp_own, seg_gt_c).subtract_accum(seg_rec)
                        seg_main_delta = _min_accum(sp_own.subtract_accum(seg_rec_m), seg_head)
                    else:
                        seg_head = s_acc.subtract_accum(seg_rec)
                        seg_main_delta = seg_head
                    if not seg_main_delta.is_nonzero() and not seg_c_dated:
                        continue
                    if seg_main_delta.is_nonzero():
                        _hd = lambda i: _turn_local_date(cur_turns[i], target_tz) is not None
                        unmet_in_seg = [
                            i
                            for i in matched_idxs
                            if not cur_turns[i].metered
                            and cur_turns[i].status == "completed"
                            and _hd(i)
                        ] or [i for i in matched_idxs if not cur_turns[i].metered and _hd(i)]
                        target_idxs = unmet_in_seg or [
                            i for i in matched_idxs if cur_turns[i].status == "completed" and _hd(i)
                        ]
                        if target_idxs:
                            cur_turns = _distribute_to_turns(
                                cur_turns,
                                target_idxs,
                                seg_main_delta,
                                "maso",
                                s_m,
                                add_to_existing=True,
                            )
                        else:
                            c_iso = (
                                datetime.fromtimestamp(seg_ts, tz=timezone.utc).isoformat()
                                if seg_ts is not None
                                else meta.get("created_at")
                            )
                            cur_turns.append(
                                _TurnUsageRecord(
                                    f"maso-rot:{seg_asid}",
                                    next_seq,
                                    c_iso,
                                    "completed",
                                    "maso",
                                    s_m,
                                    True,
                                    seg_main_delta,
                                    _CountersAccum(),
                                    {},
                                    {s_m: (_sum_acc(seg_main_delta), _CountersAccum())},
                                )
                            )
                            next_seq += 1
                        seg_head = seg_head.subtract_accum(seg_main_delta)
                    for sc_id, sc_tot, sc_dl in seg_c_dated:
                        if not seg_head.is_nonzero():
                            break
                        r_ct = _CountersAccum()
                        r_cd: Dict[Optional[date], _CountersAccum] = {}
                        for tr in cur_turns:
                            if sc_id in tr.children_by_thread:
                                cu = tr.children_by_thread[sc_id][0]
                                r_ct.add_accum(cu)
                                r_cd.setdefault(
                                    _turn_local_date(tr, target_tz), _CountersAccum()
                                ).add_accum(cu)
                        c_miss = _min_accum(sc_tot.subtract_accum(r_ct), seg_head)
                        rem_sc = c_miss
                        for d_k, d_gt, d_ts, d_md in sc_dl if rem_sc.is_nonzero() else []:
                            d_del = _min_accum(
                                d_gt.subtract_accum(r_cd.get(d_k, _CountersAccum())), rem_sc
                            )
                            if d_del.is_nonzero():
                                _attach_child_to_turns_by_date(
                                    cur_turns, sc_id, d_del, d_ts, d_md, "maso", s_m, target_tz
                                )
                                rem_sc, seg_head = rem_sc.subtract_accum(
                                    d_del
                                ), seg_head.subtract_accum(d_del)
                        if rem_sc.is_nonzero() and sc_dl:
                            _, _, l_ts, l_md = sc_dl[-1]
                            _attach_child_to_turns_by_date(
                                cur_turns, sc_id, rem_sc, l_ts, l_md, "maso", s_m, target_tz
                            )
                            seg_head = seg_head.subtract_accum(rem_sc)
                        next_seq = (cur_turns[-1].sequence + 1) if cur_turns else next_seq
                l_ca = (
                    cur_turns[-1].created_at if cur_turns else (sd.last_created_at if sd else None)
                )
                enriched_streams[sid] = _StreamUsageData(
                    sd.stream_name if sd else sid, sid, cur_turns, l_ca
                )
                meta["supplemented_maso"] = True

        elif prov == "cursor" and isinstance(agent_sid, str) and agent_sid:
            used_tok, created_ts, store_mod, _parent_id, sub_states = (
                _enr._read_cursor_store_details_cached(agent_sid)
            )
            if store_mod and not meta.get("model"):
                meta["model"] = store_mod
            c_mod = meta.get("model") or store_mod or "cursor (default)"
            new_turns = list(raw_turns)
            turns_changed = False

            if used_tok > 0:
                rec_acc = _CountersAccum()
                for tr in new_turns:
                    if tr.metered:
                        rec_acc.add_accum(tr.main_usage)
                rem_tot = max(0, used_tok - rec_acc.gross_total)
                if rem_tot > 0:
                    delta_acc = _CountersAccum(rem_tot, rem_tot, 0, 0, 0, 0, rem_tot, rem_tot)
                    meta["model"] = meta.get("model") or c_mod
                    unmetered_idxs = [
                        i
                        for i, tr in enumerate(new_turns)
                        if not tr.metered and tr.status == "completed"
                    ] or [i for i, tr in enumerate(new_turns) if not tr.metered]
                    if unmetered_idxs:
                        new_turns = _distribute_to_turns(
                            new_turns, unmetered_idxs, delta_acc, "cursor", c_mod
                        )
                        turns_changed = True
                    elif not new_turns:
                        c_iso = (
                            datetime.fromtimestamp(created_ts, tz=timezone.utc).isoformat()
                            if created_ts
                            else meta.get("created_at")
                        )
                        new_turns.append(
                            _TurnUsageRecord(
                                f"cursor-store:{agent_sid}",
                                0,
                                c_iso,
                                "completed",
                                "cursor",
                                c_mod,
                                True,
                                delta_acc,
                                _CountersAccum(),
                                {},
                                {c_mod: (_sum_acc(delta_acc), _CountersAccum())},
                            )
                        )
                        turns_changed = True

            # Attach native Cursor subagents (`subagentInfo.rootParentAgentId` / `parentAgentId`)
            for child_sid in cursor_children_by_parent.get(agent_sid, []):
                if child_sid in known_cursor_asids:
                    continue
                c_tok, c_ca_ts, c_store_mod, _, _ = _enr._read_cursor_store_details_cached(
                    child_sid
                )
                if c_tok <= 0:
                    continue
                rec_c_tok = sum(
                    tr.children_by_thread[child_sid][0].gross_total
                    for tr in new_turns
                    if child_sid in tr.children_by_thread
                )
                rem_c_tok = max(0, c_tok - rec_c_tok)
                if rem_c_tok <= 0:
                    continue
                st_ts, st_mod = sub_states.get(child_sid, (None, None))
                eff_c_ts = st_ts or c_ca_ts or created_ts
                eff_c_mod = st_mod or c_store_mod or c_mod
                c_acc = _CountersAccum(rem_c_tok, rem_c_tok, 0, 0, 0, 0, rem_c_tok, rem_c_tok)
                _attach_child_to_turns_by_date(
                    new_turns,
                    child_sid,
                    c_acc,
                    eff_c_ts,
                    eff_c_mod,
                    "cursor",
                    c_mod,
                    target_tz,
                )
                turns_changed = True

            if turns_changed:
                l_ca = (
                    new_turns[-1].created_at if new_turns else (sd.last_created_at if sd else None)
                )
                enriched_streams[sid] = _StreamUsageData(
                    sd.stream_name if sd else sid, sid, new_turns, l_ca
                )

        elif prov == "claude" and isinstance(agent_sid, str) and agent_sid:
            c_turns, sub_msgs, alias_to_tid = _enr._read_claude_jsonl_turns(
                agent_sid, meta.get("model")
            )
            if c_turns or sub_msgs:
                first_mod = next(
                    (ct.model for ct in c_turns if ct.model),
                    next((sm.model for sm in sub_msgs if sm.model), meta.get("model")),
                )
                if first_mod and not meta.get("model"):
                    meta["model"] = first_mod
                if not raw_turns:
                    out_turns = [
                        _clone_claude_turn(
                            ct, sequence=idx, created_at=ct.created_at or meta.get("created_at")
                        )
                        for idx, ct in enumerate(c_turns)
                    ]
                    _enr._attach_claude_subagent_threads(
                        out_turns, sub_msgs, target_tz, meta.get("model"), alias_to_tid
                    )
                    if out_turns:
                        enriched_streams[sid] = _StreamUsageData(
                            sid, sid, out_turns, out_turns[-1].created_at
                        )
                else:
                    new_turns, turns_changed = _enr._reconcile_claude_turns_with_jsonl(
                        raw_turns, c_turns, target_tz, meta.get("model")
                    )
                    subs_changed = _enr._attach_claude_subagent_threads(
                        new_turns, sub_msgs, target_tz, meta.get("model"), alias_to_tid
                    )
                    if turns_changed or subs_changed:
                        l_ca = (
                            new_turns[-1].created_at
                            if new_turns
                            else (sd.last_created_at if sd else None)
                        )
                        enriched_streams[sid] = _StreamUsageData(
                            sd.stream_name if sd else sid, sid, new_turns, l_ca
                        )

        elif prov == "codex" and isinstance(agent_sid, str) and agent_sid:
            _ptid, _htid, _hsid, x_ca, x_mod, cum_u, event_deltas = _read_codex_file_details(
                agent_sid
            )
            c_mod = (
                meta.get("model")
                or x_mod
                or (
                    cum_u.get("model")
                    if isinstance(cum_u, dict) and isinstance(cum_u.get("model"), str)
                    else None
                )
                or "codex (default)"
            )
            if c_mod and not meta.get("model"):
                meta["model"] = c_mod
            new_turns = list(raw_turns)
            turns_changed = False

            # Step A: Deduplicate post-restart cumulative child re-emissions in `new_turns`
            # when a child thread's rollout file has authoritative lifetime usage `gt_c_acc`.
            all_stream_child_tids = {tid for tr in new_turns for tid in tr.children_by_thread}
            for c_tid in all_stream_child_tids:
                _, _, _, _, c_x_mod, c_cum_u, _ = _read_codex_file_details(c_tid)
                if c_cum_u is None:
                    continue
                gt_c_acc = _CountersAccum()
                gt_c_acc.add_dict(c_cum_u, source="codex")
                sum_rec_c = _CountersAccum()
                for tr in new_turns:
                    if c_tid in tr.children_by_thread:
                        sum_rec_c.add_accum(tr.children_by_thread[c_tid][0])
                if sum_rec_c.gross_total > gt_c_acc.gross_total:
                    running_c = _CountersAccum()
                    for idx, tr in enumerate(new_turns):
                        if c_tid not in tr.children_by_thread:
                            continue
                        cur_c, cur_cm = tr.children_by_thread[c_tid]
                        if (
                            running_c.is_nonzero()
                            and _sum_acc(running_c, cur_c).gross_total > gt_c_acc.gross_total
                        ):
                            capped_c = gt_c_acc.subtract_accum(running_c)
                            diff_c = cur_c.subtract_accum(capped_c)
                            new_c_map = dict(tr.children_by_thread)
                            if capped_c.is_nonzero():
                                new_c_map[c_tid] = (capped_c, cur_cm or c_x_mod or c_mod)
                            else:
                                new_c_map.pop(c_tid, None)
                            new_c_tot = tr.child_usage.subtract_accum(diff_c)
                            new_bm = {
                                k: (_sum_acc(v[0]), _sum_acc(v[1])) for k, v in tr.by_model.items()
                            }
                            rem_bm_d = diff_c
                            for b_k in [
                                *(c for c in (cur_cm, tr.model, c_x_mod, c_mod) if c in new_bm),
                                *new_bm.keys(),
                            ]:
                                if not rem_bm_d.is_nonzero():
                                    break
                                mp, cp = new_bm[b_k]
                                if cp.is_nonzero():
                                    sc = _min_accum(cp, rem_bm_d)
                                    new_bm[b_k], rem_bm_d = (
                                        mp,
                                        cp.subtract_accum(sc),
                                    ), rem_bm_d.subtract_accum(sc)
                            if new_bm:
                                new_c_tot = _sum_acc(*(v[1] for v in new_bm.values()))
                            new_turns[idx] = _TurnUsageRecord(
                                tr.turn_id,
                                tr.sequence,
                                tr.created_at,
                                tr.status,
                                "codex",
                                tr.model or c_mod,
                                tr.main_usage.is_nonzero() or new_c_tot.is_nonzero(),
                                tr.main_usage,
                                new_c_tot,
                                new_c_map,
                                new_bm,
                                tr.child_message_ids,
                                tr.tab_id,
                            )
                            turns_changed = True
                            running_c.add_accum(capped_c)
                        else:
                            running_c.add_accum(cur_c)

            # Step B: Reconcile main usage from `<agent_sid>.jsonl` per local date
            if cum_u is not None:
                cum_acc = _CountersAccum()
                cum_acc.add_dict(cum_u, source="codex")
                rec_main_acc = _CountersAccum()
                for tr in new_turns:
                    if tr.metered:
                        rec_main_acc.add_accum(tr.main_usage)
                rem_main_tot = cum_acc.subtract_accum(rec_main_acc)
                if rem_main_tot.is_nonzero():
                    _hd = lambda t: _turn_local_date(t, target_tz) is not None
                    unmetered_idxs = [
                        i
                        for i, t in enumerate(new_turns)
                        if not t.metered and t.status == "completed" and _hd(t)
                    ] or [i for i, t in enumerate(new_turns) if not t.metered and _hd(t)]
                    event_dates: Set[date] = set()
                    for ts, _, _ in event_deltas:
                        ev_dt = _parse_iso_dt(ts) if ts else None
                        if ev_dt is not None:
                            event_dates.add(ev_dt.astimezone(target_tz).date())
                    if len(event_dates) <= 1 and unmetered_idxs:
                        new_turns = _distribute_to_turns(
                            new_turns, unmetered_idxs, rem_main_tot, "codex", c_mod
                        )
                        turns_changed = True
                    elif event_deltas:
                        gt_by_date: Dict[Optional[date], Tuple[_CountersAccum, str, str]] = {}
                        for ts_s, d_acc, d_mod in event_deltas:
                            dt_v = _parse_iso_dt(ts_s) if ts_s else None
                            d_k = dt_v.astimezone(target_tz).date() if dt_v else None
                            p_a, p_ts, p_m = gt_by_date.get(
                                d_k, (_CountersAccum(), ts_s or x_ca or "", d_mod or c_mod)
                            )
                            gt_by_date[d_k] = (
                                _sum_acc(p_a, d_acc),
                                ts_s or p_ts,
                                d_mod or p_m,
                            )
                        rec_by_date: Dict[Optional[date], _CountersAccum] = {}
                        for tr in new_turns:
                            if tr.metered and tr.main_usage.is_nonzero():
                                dk = _turn_local_date(tr, target_tz)
                                rec_by_date.setdefault(dk, _CountersAccum()).add_accum(
                                    tr.main_usage
                                )
                        budget = rem_main_tot
                        for d_k, (day_gt, day_ts_s, day_mod) in gt_by_date.items():
                            if not budget.is_nonzero():
                                break
                            day_rec = rec_by_date.get(d_k, _CountersAccum())
                            day_delta = _min_accum(day_gt.subtract_accum(day_rec), budget)
                            if not day_delta.is_nonzero():
                                continue
                            budget = budget.subtract_accum(day_delta)
                            day_unmet = [
                                i
                                for i, tr in enumerate(new_turns)
                                if not tr.metered and _turn_local_date(tr, target_tz) == d_k
                            ]
                            day_any = day_unmet or [
                                i
                                for i, tr in enumerate(new_turns)
                                if _turn_local_date(tr, target_tz) == d_k
                            ]
                            if day_any:
                                new_turns = _distribute_to_turns(
                                    new_turns,
                                    day_any,
                                    day_delta,
                                    "codex",
                                    day_mod,
                                    add_to_existing=not bool(day_unmet),
                                )
                            else:
                                seq = (new_turns[-1].sequence + 1) if new_turns else 0
                                new_turns.append(
                                    _TurnUsageRecord(
                                        f"codex-jsonl:{agent_sid}:{d_k}",
                                        seq,
                                        day_ts_s or x_ca or meta.get("created_at"),
                                        "completed",
                                        "codex",
                                        day_mod,
                                        True,
                                        day_delta,
                                        _CountersAccum(),
                                        {},
                                        {day_mod: (_sum_acc(day_delta), _CountersAccum())},
                                    )
                                )
                            turns_changed = True

            # Step C: Attach native Codex child subagent rollout files (`parent_thread_id`)
            for child_sid in codex_children_by_parent.get(agent_sid, []):
                if child_sid in known_codex_asids:
                    continue
                _, _, _, c_ca_str, c_x_mod, c_cum_u, c_deltas = _read_codex_file_details(child_sid)
                if c_cum_u is None:
                    continue
                gt_c_acc = _CountersAccum()
                gt_c_acc.add_dict(c_cum_u, source="codex")
                rec_c_acc = _CountersAccum()
                for tr in new_turns:
                    if child_sid in tr.children_by_thread:
                        rec_c_acc.add_accum(tr.children_by_thread[child_sid][0])
                rem_c_acc = gt_c_acc.subtract_accum(rec_c_acc)
                if not rem_c_acc.is_nonzero():
                    continue
                if c_deltas:
                    c_gt_by_d: Dict[
                        Optional[date], Tuple[_CountersAccum, Optional[float], Optional[str]]
                    ] = {}
                    for d_ts_s, d_a, d_m in c_deltas:
                        d_dt = _parse_iso_dt(d_ts_s) if d_ts_s else None
                        d_ep = d_dt.timestamp() if d_dt else None
                        d_k = d_dt.astimezone(target_tz).date() if d_dt else None
                        pr_a, pr_ep, pr_m = c_gt_by_d.get(d_k, (_CountersAccum(), None, None))
                        c_gt_by_d[d_k] = (
                            _sum_acc(pr_a, d_a),
                            d_ep or pr_ep,
                            d_m or pr_m or c_x_mod or c_mod,
                        )
                    c_rec_by_d: Dict[Optional[date], _CountersAccum] = {}
                    for tr in new_turns:
                        if child_sid in tr.children_by_thread:
                            dk = _turn_local_date(tr, target_tz)
                            c_rec_by_d.setdefault(dk, _CountersAccum()).add_accum(
                                tr.children_by_thread[child_sid][0]
                            )
                    rem_cb = rem_c_acc
                    for d_k, (d_gt_a, d_ep, d_md) in c_gt_by_d.items():
                        if not rem_cb.is_nonzero():
                            break
                        d_rec_a = c_rec_by_d.get(d_k, _CountersAccum())
                        d_del = _min_accum(d_gt_a.subtract_accum(d_rec_a), rem_cb)
                        if d_del.is_nonzero():
                            _attach_child_to_turns_by_date(
                                new_turns, child_sid, d_del, d_ep, d_md, "codex", c_mod, target_tz
                            )
                            rem_cb, turns_changed = rem_cb.subtract_accum(d_del), True
                    if rem_cb.is_nonzero():
                        l_dt = _parse_iso_dt(c_deltas[-1][0]) if c_deltas[-1][0] else None
                        l_ep, eff_m = (l_dt.timestamp() if l_dt else None), (c_x_mod or c_mod)
                        _attach_child_to_turns_by_date(
                            new_turns, child_sid, rem_cb, l_ep, eff_m, "codex", c_mod, target_tz
                        )
                        turns_changed = True
                else:
                    c_dt = _parse_iso_dt(c_ca_str) if c_ca_str else None
                    c_ep, eff_m = (c_dt.timestamp() if c_dt else None), (c_x_mod or c_mod)
                    _attach_child_to_turns_by_date(
                        new_turns, child_sid, rem_c_acc, c_ep, eff_m, "codex", c_mod, target_tz
                    )
                    turns_changed = True

            if turns_changed:
                l_ca = (
                    new_turns[-1].created_at if new_turns else (sd.last_created_at if sd else None)
                )
                enriched_streams[sid] = _StreamUsageData(
                    sd.stream_name if sd else sid, sid, new_turns, l_ca
                )

    return enriched_streams, maso_backfill_by_sid
