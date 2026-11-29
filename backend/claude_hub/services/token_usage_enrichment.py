"""Provider-specific historical and local-store token usage enrichment helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ..models.agent_stream import normalize_provider_usage
from .token_usage_helpers import (
    _MASO_INDEX_HEADER_CACHE,
    _clone_claude_turn,
    _CountersAccum,
    _distribute_to_turns,
    _extract_cursor_root_used_tokens,
    _match_unreferenced_maso_sessions,
    _parse_codex_jsonl_tail,
    _parse_iso_dt,
    _read_maso_index_header,
    _scale_accum,
    _StreamUsageData,
    _sum_acc,
    _turn_local_date,
    _TurnUsageRecord,
    recover_retired_workspace_sessions,
)

_CURSOR_STORE_INDEX_CACHE: Tuple[float, Dict[str, Path]] = (0.0, {})
_CURSOR_SESSION_USAGE_CACHE: Dict[str, Tuple[int, int, int, int, int]] = {}
_CLAUDE_JSONL_INDEX_CACHE: Tuple[float, Dict[str, Path], Dict[str, List[Path]]] = (0.0, {}, {})
_CLAUDE_FILE_MESSAGES_CACHE: Dict[
    str, Tuple[int, int, int, List["_ClaudeMessageUsage"], Dict[str, str]]
] = {}
_CLAUDE_SESSION_TURNS_CACHE: Dict[
    str,
    Tuple[
        Tuple[Tuple[str, int, int, int], ...],
        List[_TurnUsageRecord],
        List["_ClaudeMessageUsage"],
        Dict[str, str],
    ],
] = {}
_CODEX_JSONL_INDEX_CACHE: Tuple[float, Dict[str, Path]] = (0.0, {})
_CODEX_SESSION_USAGE_CACHE: Dict[str, Tuple[int, int, int, Optional[Dict[str, Any]]]] = {}


def _file_sig(p: Path) -> Tuple[int, int, int]:
    st = p.stat()
    mtime_ns, sz = st.st_mtime_ns, st.st_size
    crc = 0
    try:
        with p.open("rb") as f:
            if sz > 4096:
                f.seek(sz - 4096)
            crc = zlib.crc32(f.read(4096))
    except OSError:
        pass
    return mtime_ns, sz, crc


def compute_local_enrichment_fingerprint() -> str:
    """Compute a fast fingerprint over local Claude, Codex, and Cursor ledger files and refresh index caches."""
    global _CLAUDE_JSONL_INDEX_CACHE, _CODEX_JSONL_INDEX_CACHE, _CURSOR_STORE_INDEX_CACHE
    home = Path.home()
    now_mono = time.monotonic()
    now_ns = time.time_ns()
    h = hashlib.blake2b(str(home).encode("utf-8"), digest_size=12)

    claude_by_sid: Dict[str, Path] = {}
    claude_subs: Dict[str, List[Path]] = {}
    codex_by_sid: Dict[str, Path] = {}
    cursor_by_sid: Dict[str, Path] = {}

    def _tail_crc_if_needed(path_str: str, st: os.stat_result) -> int:
        if abs(now_ns - st.st_mtime_ns) < 5_000_000_000:
            try:
                with open(path_str, "rb") as f:
                    if st.st_size > 4096:
                        f.seek(st.st_size - 4096)
                    return zlib.crc32(f.read(4096))
            except OSError:
                return 0
        return 0

    def _walk(kind: str, dir_path: str, parent_name: str = "", grand_name: str = "") -> None:
        try:
            with os.scandir(dir_path) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    _walk(kind, e.path, e.name, parent_name)
                elif kind in ("c", "x") and e.name.endswith(".jsonl"):
                    st = e.stat(follow_symlinks=False)
                    crc = _tail_crc_if_needed(e.path, st)
                    h.update(
                        f"{kind}:{e.path}:{st.st_mtime_ns}:{st.st_size}:{crc};".encode("utf-8")
                    )
                    p_obj = Path(e.path)
                    if kind == "c":
                        if parent_name == "subagents" and grand_name:
                            claude_subs.setdefault(grand_name, []).append(p_obj)
                        else:
                            claude_by_sid[p_obj.stem] = p_obj
                    elif len(p_obj.stem) >= 36:
                        codex_by_sid[p_obj.stem[-36:]] = p_obj
                elif kind == "u" and e.name in ("store.db", "store.db-wal"):
                    st = e.stat(follow_symlinks=False)
                    crc = _tail_crc_if_needed(e.path, st)
                    h.update(f"u:{e.path}:{st.st_mtime_ns}:{st.st_size}:{crc};".encode("utf-8"))
                    if e.name == "store.db" and parent_name:
                        cursor_by_sid[parent_name] = Path(e.path)
            except OSError:
                continue

    c_root = home / ".claude" / "projects"
    if c_root.is_dir():
        _walk("c", str(c_root), c_root.name)
    _CLAUDE_JSONL_INDEX_CACHE = (now_mono, claude_by_sid, claude_subs)

    x_root = home / ".codex" / "sessions"
    if x_root.is_dir():
        _walk("x", str(x_root))
    _CODEX_JSONL_INDEX_CACHE = (now_mono, codex_by_sid)

    for u_root in (home / ".cursor" / "chats", home / ".cursor" / "acp-sessions"):
        if u_root.is_dir():
            _walk("u", str(u_root), u_root.name)
    _CURSOR_STORE_INDEX_CACHE = (now_mono, cursor_by_sid)

    return h.hexdigest()


_AGENT_FILE_RE = re.compile(r"\bagent-([A-Za-z0-9_-]+)\b")
_AGENT_ID_STR_RE = re.compile(r"\bagent[_-]?id\s*[:=]\s*['\"]?([A-Za-z0-9_-]+)", re.IGNORECASE)


def _bind_agent_alias(alias_map: Dict[str, str], raw_aid: str, tool_uid: str) -> None:
    clean_aid = raw_aid.strip().removesuffix(".jsonl")
    if clean_aid.startswith("agent-"):
        clean_aid = clean_aid[6:]
    if clean_aid and tool_uid:
        alias_map[clean_aid] = tool_uid
        alias_map[f"agent-{clean_aid}"] = tool_uid


@dataclass
class _ClaudeMessageUsage:
    thread_id: Optional[str]
    message_id: Optional[str]
    turn_index: int
    timestamp: Optional[str]
    model: Optional[str]
    usage: Dict[str, Any]
    accum: _CountersAccum
    file_thread_id: Optional[str] = None


def _index_cursor_stores() -> Dict[str, Path]:
    if time.monotonic() - _CURSOR_STORE_INDEX_CACHE[0] >= 15.0 or not _CURSOR_STORE_INDEX_CACHE[1]:
        compute_local_enrichment_fingerprint()
    return _CURSOR_STORE_INDEX_CACHE[1]


def _read_cursor_store_summary(agent_sid: str) -> int:
    stores = _index_cursor_stores()
    db_p = stores.get(agent_sid)
    if db_p is None or not db_p.is_file():
        return 0
    try:
        mtime_ns, sz, crc = _file_sig(db_p)
        wal_p = db_p.with_name("store.db-wal")
        wal_ns = wal_p.stat().st_mtime_ns if wal_p.exists() else 0
    except OSError:
        return 0
    cached = _CURSOR_SESSION_USAGE_CACHE.get(agent_sid)
    if (
        cached is not None
        and cached[0] == mtime_ns
        and cached[1] == wal_ns
        and cached[2] == sz
        and cached[3] == crc
    ):
        return cached[4]

    used_tok = _extract_cursor_root_used_tokens(db_p)
    _CURSOR_SESSION_USAGE_CACHE[agent_sid] = (mtime_ns, wal_ns, sz, crc, used_tok)
    return used_tok


def _index_claude_jsonls() -> Tuple[Dict[str, Path], Dict[str, List[Path]]]:
    if time.monotonic() - _CLAUDE_JSONL_INDEX_CACHE[0] >= 15.0 or (
        not _CLAUDE_JSONL_INDEX_CACHE[1] and not _CLAUDE_JSONL_INDEX_CACHE[2]
    ):
        compute_local_enrichment_fingerprint()
    return _CLAUDE_JSONL_INDEX_CACHE[1], _CLAUDE_JSONL_INDEX_CACHE[2]


def _parse_claude_jsonl_messages(
    jf: Path,
    *,
    default_thread_id: Optional[str] = None,
    default_model: Optional[str] = None,
    skip_sidechain: bool = True,
) -> Tuple[List[_ClaudeMessageUsage], Dict[str, str]]:
    """Canonical Claude JSONL parser: deduplicates by (thread_id, message.id) keeping latest/final valid usage and extracts subagent aliases."""
    try:
        mtime_ns, sz, crc = _file_sig(jf)
    except OSError:
        return [], {}
    cache_key = f"{jf}|{default_thread_id or ''}|{int(skip_sidechain)}"
    cached = _CLAUDE_FILE_MESSAGES_CACHE.get(cache_key)
    if cached is not None and cached[0] == mtime_ns and cached[1] == sz and cached[2] == crc:
        return cached[3], cached[4]

    fallback_ts: Optional[str] = None
    try:
        fallback_ts = datetime.fromtimestamp(mtime_ns / 1e9, tz=timezone.utc).isoformat()
    except OSError:
        pass

    by_key: Dict[str, _ClaudeMessageUsage] = {}
    unkeyed: List[_ClaudeMessageUsage] = []
    key_order: List[str] = []
    alias_map: Dict[str, str] = {}
    turn_idx = 0
    cur_ts: Optional[str] = None
    eff_model: Optional[str] = default_model
    has_msg_in_turn = False

    try:
        for ln in jf.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            obj = json.loads(ln)
            if not isinstance(obj, dict) or obj.get("isMeta") or obj.get("isCompactSummary"):
                continue
            raw_ptid_any = obj.get("parent_tool_use_id")
            ptid_any = (
                str(raw_ptid_any).strip()
                if isinstance(raw_ptid_any, str) and raw_ptid_any.strip()
                else None
            )
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
            if ptid_any:
                if isinstance(obj.get("agentId"), str) and obj["agentId"].strip():
                    _bind_agent_alias(alias_map, obj["agentId"], ptid_any)
                if msg is not None and isinstance(msg.get("id"), str) and msg["id"].strip():
                    alias_map[msg["id"].strip()] = ptid_any
            if skip_sidechain and obj.get("isSidechain"):
                continue
            top_type = obj.get("type")
            ts_str = (
                obj["timestamp"].strip()
                if isinstance(obj.get("timestamp"), str) and obj["timestamp"].strip()
                else None
            )
            if ts_str is not None:
                cur_ts = ts_str
            if top_type == "user" and msg is not None:
                content = msg.get("content")
                tur = obj.get("toolUseResult")
                tur_aid: Optional[str] = None
                if isinstance(tur, dict):
                    raw_ta = tur.get("agentId") or tur.get("agent_id")
                    if isinstance(raw_ta, str) and raw_ta.strip():
                        tur_aid = raw_ta.strip()
                if isinstance(content, list):
                    for blk in content:
                        if not isinstance(blk, dict):
                            continue
                        t_uid = (
                            blk["tool_use_id"].strip()
                            if isinstance(blk.get("tool_use_id"), str)
                            and blk["tool_use_id"].strip()
                            else None
                        )
                        if not t_uid:
                            continue
                        if tur_aid:
                            _bind_agent_alias(alias_map, tur_aid, t_uid)
                        if isinstance(blk.get("agentId"), str) and blk["agentId"].strip():
                            _bind_agent_alias(alias_map, blk["agentId"], t_uid)
                        b_text = json.dumps(blk.get("content", ""), ensure_ascii=False)
                        for m_af in _AGENT_FILE_RE.finditer(b_text):
                            _bind_agent_alias(alias_map, m_af.group(1), t_uid)
                        for m_ai in _AGENT_ID_STR_RE.finditer(b_text):
                            _bind_agent_alias(alias_map, m_ai.group(1), t_uid)
                is_tool_res = (
                    isinstance(content, list)
                    and bool(content)
                    and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
                )
                if not is_tool_res and has_msg_in_turn:
                    turn_idx += 1
                    has_msg_in_turn = False
            if msg is not None and isinstance(msg.get("usage"), dict):
                m_str = msg.get("model") if isinstance(msg.get("model"), str) else eff_model
                u = normalize_provider_usage({**msg["usage"], "model": m_str}, "claude")
                if u is not None:
                    u_acc = _CountersAccum()
                    u_acc.add_dict(u, source="claude")
                    if u_acc.is_nonzero():
                        sub_tid = ptid_any or default_thread_id
                        u_mod = (
                            (u.get("model") if isinstance(u.get("model"), str) else None)
                            or eff_model
                            or "claude (unspecified)"
                        )
                        if u_mod != "claude (unspecified)":
                            eff_model = u_mod
                        raw_mid = msg.get("id")
                        rec = _ClaudeMessageUsage(
                            thread_id=sub_tid,
                            message_id=raw_mid if isinstance(raw_mid, str) and raw_mid else None,
                            turn_index=turn_idx,
                            timestamp=ts_str or cur_ts or fallback_ts,
                            model=u_mod,
                            usage=u,
                            accum=u_acc,
                            file_thread_id=default_thread_id,
                        )
                        has_msg_in_turn = True
                        if rec.message_id is not None:
                            mkey = rec.message_id
                            prev = by_key.get(mkey)
                            if prev is None:
                                key_order.append(mkey)
                                by_key[mkey] = rec
                            elif rec.accum.gross_total >= prev.accum.gross_total:
                                if (
                                    not ptid_any
                                    and prev.thread_id
                                    and prev.thread_id != default_thread_id
                                ):
                                    rec.thread_id = prev.thread_id
                                by_key[mkey] = rec
                        else:
                            unkeyed.append(rec)
            if top_type == "result" and not obj.get("parent_tool_use_id") and has_msg_in_turn:
                turn_idx += 1
                has_msg_in_turn = False
    except Exception:
        return [], {}

    merged = [by_key[k] for k in key_order] + unkeyed
    _CLAUDE_FILE_MESSAGES_CACHE[cache_key] = (mtime_ns, sz, crc, merged, alias_map)
    return merged, alias_map


def _read_claude_jsonl_turns(
    agent_sid: str, default_model: Optional[str]
) -> Tuple[List[_TurnUsageRecord], List[_ClaudeMessageUsage], Dict[str, str]]:
    by_sid, subs_by_parent = _index_claude_jsonls()
    jf = by_sid.get(agent_sid)
    sub_jfs = sorted(subs_by_parent.get(agent_sid, []))
    if (jf is None or not jf.is_file()) and not sub_jfs:
        return [], [], {}

    file_sigs: List[Tuple[str, int, int, int]] = []
    for p in ([jf] if (jf and jf.is_file()) else []) + sub_jfs:
        try:
            m_ns, s_z, c_rc = _file_sig(p)
            file_sigs.append((str(p), m_ns, s_z, c_rc))
        except OSError:
            continue
    sig_tuple = tuple(file_sigs)
    cached = _CLAUDE_SESSION_TURNS_CACHE.get(agent_sid)
    if cached is not None and cached[0] == sig_tuple:
        return cached[1], cached[2], cached[3]

    main_msgs, main_aliases = (
        _parse_claude_jsonl_messages(jf, default_model=default_model, skip_sidechain=True)
        if (jf and jf.is_file())
        else ([], {})
    )
    eff_model = next((m.model for m in main_msgs if m.model), default_model)
    alias_to_tid: Dict[str, str] = dict(main_aliases)

    turns_by_idx: Dict[int, List[_ClaudeMessageUsage]] = {}
    for m in main_msgs:
        turns_by_idx.setdefault(m.turn_index, []).append(m)

    parsed_turns: List[_TurnUsageRecord] = []
    for seq_i, t_idx in enumerate(sorted(turns_by_idx)):
        msgs = turns_by_idx[t_idx]
        m_acc = _CountersAccum()
        c_acc = _CountersAccum()
        c_threads: Dict[str, Tuple[_CountersAccum, Optional[str]]] = {}
        c_mids: Dict[str, Set[str]] = {}
        by_m: Dict[str, Tuple[_CountersAccum, _CountersAccum]] = {}
        t_ts: Optional[str] = None
        t_mod: Optional[str] = eff_model
        for m in msgs:
            if m.timestamp:
                t_ts = m.timestamp
            if m.model and m.model != "claude (unspecified)":
                t_mod = m.model
            mk = m.model or t_mod or "claude (unspecified)"
            mp, cp = by_m.get(mk, (_CountersAccum(), _CountersAccum()))
            if m.thread_id:
                c_acc.add_accum(m.accum)
                prev_c, prev_cm = c_threads.get(m.thread_id, (_CountersAccum(), mk))
                c_threads[m.thread_id] = (_sum_acc(prev_c, m.accum), prev_cm or mk)
                by_m[mk] = (mp, _sum_acc(cp, m.accum))
                if m.message_id:
                    c_mids.setdefault(m.thread_id, set()).add(m.message_id)
                    alias_to_tid[m.message_id] = m.thread_id
            else:
                m_acc.add_accum(m.accum)
                by_m[mk] = (_sum_acc(mp, m.accum), cp)
        parsed_turns.append(
            _TurnUsageRecord(
                turn_id=f"claude-jsonl:{agent_sid}:{seq_i}",
                sequence=seq_i,
                created_at=t_ts,
                status="completed",
                provider="claude",
                model=t_mod,
                metered=True,
                main_usage=m_acc,
                child_usage=c_acc,
                children_by_thread=c_threads,
                by_model=by_m,
                child_message_ids=c_mids,
            )
        )

    # Keep per-message timestamps on standalone subagents/*.jsonl so local-date grouping
    # is evaluated in `target_tz` (not UTC `timestamp[:10]`).
    sub_msgs_all: List[_ClaudeMessageUsage] = []
    for sub_jf in sub_jfs:
        f_msgs, f_aliases = _parse_claude_jsonl_messages(
            sub_jf,
            default_thread_id=sub_jf.stem,
            default_model=eff_model,
            skip_sidechain=False,
        )
        alias_to_tid.update(f_aliases)
        canon_tid = alias_to_tid.get(sub_jf.stem) or next(
            (
                (alias_to_tid.get(sm.message_id or "") or sm.thread_id)
                for sm in f_msgs
                if (sm.message_id and sm.message_id in alias_to_tid)
                or (sm.thread_id and sm.thread_id != sub_jf.stem)
            ),
            None,
        )
        if canon_tid:
            alias_to_tid[sub_jf.stem] = canon_tid
            for sm in f_msgs:
                sm.thread_id = canon_tid
                if sm.message_id:
                    alias_to_tid[sm.message_id] = canon_tid
        sub_msgs_all.extend(f_msgs)

    _CLAUDE_SESSION_TURNS_CACHE[agent_sid] = (sig_tuple, parsed_turns, sub_msgs_all, alias_to_tid)
    return parsed_turns, sub_msgs_all, alias_to_tid


def _attach_claude_subagent_threads(
    turns: List[_TurnUsageRecord],
    sub_msgs: List[_ClaudeMessageUsage],
    target_tz: tzinfo,
    default_model: Optional[str],
    alias_to_tid: Optional[Dict[str, str]] = None,
) -> bool:
    """Attach standalone Claude subagent JSONL messages, deduplicating or upgrading in-place against existing tool-use threads."""
    if not sub_msgs:
        return False

    existing_threads: Set[str] = {tid for tr in turns for tid in tr.children_by_thread}
    mid_to_existing_tid: Dict[str, str] = dict(alias_to_tid or {})
    for tr in turns:
        for tid, mids in tr.child_message_ids.items():
            for mid in mids:
                mid_to_existing_tid[mid] = tid

    # Resolve file-level thread aliases (e.g. `agent-abc` -> `toolu_123`) when any message
    # in the file shares `message_id`, `agentId`, or `parent_tool_use_id` with an existing child thread.
    file_to_canon: Dict[str, str] = {}
    for sm in sub_msgs:
        f_key = sm.file_thread_id or sm.thread_id or "subagent"
        if f_key in mid_to_existing_tid:
            file_to_canon[f_key] = mid_to_existing_tid[f_key]
        elif sm.message_id and sm.message_id in mid_to_existing_tid:
            file_to_canon[f_key] = mid_to_existing_tid[sm.message_id]
        elif sm.thread_id and sm.thread_id in existing_threads and f_key not in file_to_canon:
            file_to_canon[f_key] = sm.thread_id

    # Deduplicate subagent messages per canonical thread by `message_id` (keeping latest/largest)
    dedup_by_thread: Dict[str, List[_ClaudeMessageUsage]] = {}
    seen_by_thread: Dict[str, Dict[str, _ClaudeMessageUsage]] = {}
    order_by_thread: Dict[str, List[str]] = {}
    unkeyed_by_thread: Dict[str, List[_ClaudeMessageUsage]] = {}
    for sm in sub_msgs:
        if not sm.accum.is_nonzero():
            continue
        f_key = sm.file_thread_id or sm.thread_id or "subagent"
        base_id = (
            file_to_canon.get(f_key)
            or (mid_to_existing_tid.get(sm.message_id) if sm.message_id else None)
            or sm.thread_id
            or "subagent"
        )
        if sm.message_id:
            t_seen = seen_by_thread.setdefault(base_id, {})
            prev = t_seen.get(sm.message_id)
            if prev is None:
                order_by_thread.setdefault(base_id, []).append(sm.message_id)
                t_seen[sm.message_id] = sm
            elif sm.accum.gross_total >= prev.accum.gross_total:
                t_seen[sm.message_id] = sm
        else:
            unkeyed_by_thread.setdefault(base_id, []).append(sm)

    for base_id in set(seen_by_thread) | set(unkeyed_by_thread):
        t_seen = seen_by_thread.get(base_id, {})
        t_ord = order_by_thread.get(base_id, [])
        dedup_by_thread[base_id] = [t_seen[k] for k in t_ord] + unkeyed_by_thread.get(base_id, [])

    changed = False
    # 1. Reconcile threads already metered on `turns` (e.g. `toolu_123`):
    #    Only compare/upgrade messages that belong to an existing metered turn's local date
    #    (or already-known `message_id`). Messages falling on a DIFFERENT local date (e.g.
    #    a new `11-29` standalone message on an `11-28` child thread) remain in `dedup_by_thread`
    #    so Step 2 buckets them onto their own local date in `target_tz`.
    for base_id, msgs_for_tid in list(dedup_by_thread.items()):
        if base_id not in existing_threads:
            continue
        owner_by_date: Dict[Optional[Any], int] = {}
        known_mid_to_owner: Dict[str, int] = {}
        fallback_owner_idx: Optional[int] = None
        for idx, tr in enumerate(turns):
            if base_id in tr.children_by_thread:
                fallback_owner_idx = idx
                owner_by_date[_turn_local_date(tr, target_tz)] = idx
                for mid in tr.child_message_ids.get(base_id, set()):
                    known_mid_to_owner[mid] = idx
        if fallback_owner_idx is None:
            continue
        owner_dt = _parse_iso_dt(turns[fallback_owner_idx].created_at)
        owner_date = _turn_local_date(turns[fallback_owner_idx], target_tz)

        by_owner_idx: Dict[int, List[_ClaudeMessageUsage]] = {}
        new_day_msgs: List[_ClaudeMessageUsage] = []
        for sm in msgs_for_tid:
            dt = _parse_iso_dt(sm.timestamp) if sm.timestamp else None
            sm_date = dt.astimezone(target_tz).date() if dt is not None else None
            if sm.message_id and sm.message_id in known_mid_to_owner:
                by_owner_idx.setdefault(known_mid_to_owner[sm.message_id], []).append(sm)
            elif sm_date in owner_by_date:
                by_owner_idx.setdefault(owner_by_date[sm_date], []).append(sm)
            elif (
                sm_date is None
                or None in owner_by_date
                or (
                    dt is not None
                    and owner_dt is not None
                    and (dt - owner_dt).total_seconds() <= 2.0
                )
                or (sm_date is not None and owner_date is not None and sm_date <= owner_date)
            ):
                by_owner_idx.setdefault(owner_by_date.get(None, fallback_owner_idx), []).append(sm)
            else:
                new_day_msgs.append(sm)

        if new_day_msgs:
            dedup_by_thread[base_id] = new_day_msgs
        else:
            dedup_by_thread.pop(base_id, None)

        for owner_idx, owner_msgs in by_owner_idx.items():
            sub_tot = _CountersAccum()
            sub_mod: Optional[str] = None
            sub_mids: Set[str] = set()
            for sm in owner_msgs:
                sub_tot.add_accum(sm.accum)
                if sm.model and sm.model != "claude (unspecified)":
                    sub_mod = sm.model
                if sm.message_id:
                    sub_mids.add(sm.message_id)
            t_rec = turns[owner_idx]
            prev_c, prev_cm = t_rec.children_by_thread[base_id]
            if sub_tot.gross_total > prev_c.gross_total:
                delta_acc = sub_tot.subtract_accum(prev_c)
                eff_cm = sub_mod or prev_cm
                new_c_map = dict(t_rec.children_by_thread)
                new_c_map[base_id] = (_sum_acc(prev_c, delta_acc), eff_cm)
                new_c = _sum_acc(t_rec.child_usage, delta_acc)
                new_bm = {k: (_sum_acc(v[0]), _sum_acc(v[1])) for k, v in t_rec.by_model.items()}
                mk = eff_cm or t_rec.model or default_model or "claude (unspecified)"
                mp, cp = new_bm.get(mk, (_CountersAccum(), _CountersAccum()))
                new_bm[mk] = (mp, _sum_acc(cp, delta_acc))
                new_c_mids = {k: set(v) for k, v in t_rec.child_message_ids.items()}
                new_c_mids.setdefault(base_id, set()).update(sub_mids)
                turns[owner_idx] = _TurnUsageRecord(
                    turn_id=t_rec.turn_id,
                    sequence=t_rec.sequence,
                    created_at=t_rec.created_at,
                    status=t_rec.status,
                    provider="claude",
                    model=t_rec.model or eff_cm or default_model,
                    metered=True,
                    main_usage=t_rec.main_usage,
                    child_usage=new_c,
                    children_by_thread=new_c_map,
                    by_model=new_bm,
                    child_message_ids=new_c_mids,
                )
                changed = True

    if not dedup_by_thread:
        return changed

    # 2. Group remaining unrecorded subagent messages by (base_thread_id, local_date in target_tz)
    grouped: Dict[
        Tuple[str, Optional[Any]], Tuple[_CountersAccum, Optional[str], Optional[str], Set[str]]
    ] = {}
    base_days: Dict[str, Set[Optional[Any]]] = {}
    for base_id, msgs_for_tid in dedup_by_thread.items():
        for sm in msgs_for_tid:
            dt = _parse_iso_dt(sm.timestamp) if sm.timestamp else None
            loc_date = dt.astimezone(target_tz).date() if dt is not None else None
            base_days.setdefault(base_id, set()).add(loc_date)
            g_key = (base_id, loc_date)
            prev_acc, prev_mod, prev_ts, prev_mids = grouped.get(
                g_key, (_CountersAccum(), None, None, set())
            )
            mod_val = sm.model if (sm.model and sm.model != "claude (unspecified)") else prev_mod
            if sm.message_id:
                prev_mids.add(sm.message_id)
            grouped[g_key] = (
                _sum_acc(prev_acc, sm.accum),
                mod_val,
                sm.timestamp or prev_ts,
                prev_mids,
            )

    for (base_id, loc_date), (st_acc, st_mod, st_ts, st_mids) in grouped.items():
        if not st_acc.is_nonzero():
            continue
        st_id = (
            base_id
            if (len(base_days.get(base_id, set())) <= 1 and base_id not in existing_threads)
            or loc_date is None
            else f"{base_id}:{loc_date.isoformat()}"
        )
        if st_id in existing_threads:
            continue
        st_dt = _parse_iso_dt(st_ts) if st_ts else None
        target_idx: Optional[int] = None
        if turns and loc_date is not None:
            day_cands: List[Tuple[float, int]] = []
            for idx, tr in enumerate(turns):
                if _turn_local_date(tr, target_tz) == loc_date:
                    t_dt = _parse_iso_dt(tr.created_at)
                    diff = abs((t_dt - st_dt).total_seconds()) if (t_dt and st_dt) else 0.0
                    day_cands.append((diff, idx))
            if day_cands:
                target_idx = min(day_cands, key=lambda x: x[0])[1]
        elif turns and loc_date is None:
            target_idx = len(turns) - 1

        if target_idx is not None:
            t_rec = turns[target_idx]
            new_c = _sum_acc(t_rec.child_usage, st_acc)
            new_c_map = dict(t_rec.children_by_thread)
            prev_c, prev_cm = new_c_map.get(st_id, (_CountersAccum(), st_mod))
            new_c_map[st_id] = (_sum_acc(prev_c, st_acc), prev_cm or st_mod)
            new_bm = {k: (_sum_acc(v[0]), _sum_acc(v[1])) for k, v in t_rec.by_model.items()}
            mk = st_mod or t_rec.model or default_model or "claude (unspecified)"
            mp, cp = new_bm.get(mk, (_CountersAccum(), _CountersAccum()))
            new_bm[mk] = (mp, _sum_acc(cp, st_acc))
            new_c_mids = {k: set(v) for k, v in t_rec.child_message_ids.items()}
            if st_mids:
                new_c_mids.setdefault(st_id, set()).update(st_mids)
            turns[target_idx] = _TurnUsageRecord(
                turn_id=t_rec.turn_id,
                sequence=t_rec.sequence,
                created_at=t_rec.created_at,
                status=t_rec.status,
                provider="claude",
                model=t_rec.model or st_mod or default_model,
                metered=True,
                main_usage=t_rec.main_usage,
                child_usage=new_c,
                children_by_thread=new_c_map,
                by_model=new_bm,
                child_message_ids=new_c_mids,
            )
            changed = True
        else:
            seq = (turns[-1].sequence + 1) if turns else 0
            mk = st_mod or default_model or "claude (unspecified)"
            turns.append(
                _TurnUsageRecord(
                    turn_id=f"claude-sub:{st_id}",
                    sequence=seq,
                    created_at=st_ts,
                    status="completed",
                    provider="claude",
                    model=st_mod or default_model,
                    metered=True,
                    main_usage=_CountersAccum(),
                    child_usage=_sum_acc(st_acc),
                    children_by_thread={st_id: (_sum_acc(st_acc), st_mod)},
                    by_model={mk: (_CountersAccum(), _sum_acc(st_acc))},
                    child_message_ids={st_id: set(st_mids)} if st_mids else {},
                )
            )
            changed = True
    return changed


def _reconcile_claude_turns_with_jsonl(
    raw_turns: List[_TurnUsageRecord],
    c_turns: List[_TurnUsageRecord],
    target_tz: tzinfo,
    default_model: Optional[str],
) -> Tuple[List[_TurnUsageRecord], bool]:
    """Reconcile Hub stream turns with parsed Claude JSONL turns by local date and timestamp.

    1. Match each already-metered Hub turn to its corresponding JSONL turn on the same
       local date (or within 600s if undated) and upgrade the Hub turn if the JSONL turn
       has higher final usage (e.g. progressive `output_tokens` update or inline child usage).
    2. Match remaining unmatched JSONL turns ONLY to unmetered completed Hub turns whose
       local date in `target_tz` matches (or undated Hub turns). Never pair a 2026-11-28
       JSONL turn onto a 2026-11-29 Hub turn, and never smear dated JSONL turns across
       different days' Hub turns.
    3. Any remaining dated JSONL turns whose local date has no matching unmetered Hub turn
       are appended with their own JSONL timestamp so their local date is preserved.
    """
    new_turns = list(raw_turns)
    if not c_turns:
        return new_turns, False

    changed = False
    used_c_idxs: Set[int] = set()
    metered_hub_idxs = [i for i, tr in enumerate(new_turns) if tr.metered]

    # Step 1: Match already-metered Hub turns to corresponding JSONL turns.
    # Enforce causality and strictly monotonic interval bounds:
    # - A Hub turn's completion (`h_dt`) occurs at or after its JSONL message (`c_dt <= h_dt + 2.0s`)
    #   and after the previous Hub turn's completion (`c_dt > prev_h_dt - 2.0s`).
    # - Matched JSONL turn indices (`c_idx`) must increase strictly with `h_idx`.
    last_matched_c_idx = -1
    for h_idx in metered_hub_idxs:
        h_tr = new_turns[h_idx]
        h_date = _turn_local_date(h_tr, target_tz)
        h_dt = _parse_iso_dt(h_tr.created_at)
        prev_h_dt = _parse_iso_dt(new_turns[h_idx - 1].created_at) if h_idx > 0 else None
        h_gross = h_tr.main_usage.gross_total + h_tr.child_usage.gross_total
        cands: List[Tuple[int, int, float, int]] = []
        for c_idx, ct in enumerate(c_turns):
            if c_idx <= last_matched_c_idx or c_idx in used_c_idxs:
                continue
            c_date = _turn_local_date(ct, target_tz)
            c_dt = _parse_iso_dt(ct.created_at)
            c_gross = ct.main_usage.gross_total + ct.child_usage.gross_total
            gross_diff = abs(h_gross - c_gross)
            if h_dt is not None and c_dt is not None:
                delta_s = (h_dt - c_dt).total_seconds()
                # Causal upper bound: JSONL message must not be in the future after Hub turn completion
                if delta_s < -2.0:
                    continue
                # Causal lower bound: JSONL message must be after previous Hub turn completion
                if prev_h_dt is not None and (c_dt - prev_h_dt).total_seconds() <= -2.0:
                    continue
                same_date = h_date is not None and c_date == h_date
                if delta_s <= 7200.0 or same_date:
                    prio = 0 if delta_s <= 7200.0 else 1
                    cands.append((prio, gross_diff, abs(delta_s), c_idx))
            else:
                same_date = h_date is not None and c_date == h_date
                if same_date or h_date is None or c_date is None:
                    cands.append((2, gross_diff, 0.0, c_idx))
        if cands:
            best_c_idx = min(cands)[3]
            used_c_idxs.add(best_c_idx)
            last_matched_c_idx = best_c_idx
            ct = c_turns[best_c_idx]
            merged_c_mids = {k: set(v) for k, v in h_tr.child_message_ids.items()}
            for c_tid, c_mset in ct.child_message_ids.items():
                merged_c_mids.setdefault(c_tid, set()).update(c_mset)
            # If the canonical JSONL turn has larger main or child usage than the stream snapshot,
            # upgrade the Hub turn to the authoritative JSONL counters.
            new_c_map: Dict[str, Tuple[_CountersAccum, Optional[str]]] = {}
            for tid in set(h_tr.children_by_thread) | set(ct.children_by_thread):
                h_cv = h_tr.children_by_thread.get(tid)
                c_cv = ct.children_by_thread.get(tid)
                if h_cv and c_cv:
                    new_c_map[tid] = (
                        (_sum_acc(c_cv[0]), c_cv[1] or h_cv[1])
                        if c_cv[0].gross_total > h_cv[0].gross_total
                        else (_sum_acc(h_cv[0]), h_cv[1] or c_cv[1])
                    )
                else:
                    v_cv = c_cv or h_cv
                    if v_cv:
                        new_c_map[tid] = (_sum_acc(v_cv[0]), v_cv[1])
            merged_c = _CountersAccum()
            for c_acc, _ in new_c_map.values():
                merged_c.add_accum(c_acc)
            max_summary_c = (
                _sum_acc(ct.child_usage)
                if ct.child_usage.gross_total > h_tr.child_usage.gross_total
                else _sum_acc(h_tr.child_usage)
            )
            residual_c = (
                max_summary_c.subtract_accum(merged_c)
                if max_summary_c.gross_total > merged_c.gross_total
                else _CountersAccum()
            )
            eff_c = _sum_acc(merged_c, residual_c) if new_c_map else max_summary_c
            use_m = ct.main_usage.gross_total > h_tr.main_usage.gross_total
            use_c = eff_c.gross_total > h_tr.child_usage.gross_total or len(new_c_map) > len(
                h_tr.children_by_thread
            )
            if use_m or use_c:
                new_m = _sum_acc(ct.main_usage) if use_m else _sum_acc(h_tr.main_usage)
                new_c = eff_c if use_c else _sum_acc(h_tr.child_usage)
                m_bm = ct.by_model if (use_m and ct.by_model) else h_tr.by_model
                new_bm: Dict[str, Tuple[_CountersAccum, _CountersAccum]] = {
                    mk: (_sum_acc(mv[0]), _CountersAccum())
                    for mk, mv in m_bm.items()
                    if mv[0].is_nonzero()
                }
                if new_c_map:
                    fb_m = h_tr.model or ct.model or default_model or "claude (unspecified)"
                    for c_acc, c_mod in new_c_map.values():
                        mk = c_mod or fb_m
                        mp, cp = new_bm.get(mk, (_CountersAccum(), _CountersAccum()))
                        new_bm[mk] = (mp, _sum_acc(cp, c_acc))
                    if residual_c.is_nonzero():
                        res_bm = (
                            h_tr.by_model
                            if h_tr.child_usage.gross_total >= ct.child_usage.gross_total
                            else ct.by_model
                        )
                        res_mk = next(
                            (mk for mk, mv in res_bm.items() if mv[1].is_nonzero()),
                            fb_m,
                        )
                        mp, cp = new_bm.get(res_mk, (_CountersAccum(), _CountersAccum()))
                        new_bm[res_mk] = (mp, _sum_acc(cp, residual_c))
                else:
                    c_bm = ct.by_model if (use_c and ct.by_model) else h_tr.by_model
                    for mk, mv in c_bm.items():
                        if mv[1].is_nonzero():
                            mp, cp = new_bm.get(mk, (_CountersAccum(), _CountersAccum()))
                            new_bm[mk] = (mp, _sum_acc(cp, mv[1]))
                new_turns[h_idx] = _TurnUsageRecord(
                    turn_id=h_tr.turn_id,
                    sequence=h_tr.sequence,
                    created_at=h_tr.created_at or ct.created_at,
                    status=h_tr.status,
                    provider="claude",
                    model=h_tr.model or ct.model or default_model,
                    metered=True,
                    main_usage=new_m,
                    child_usage=new_c,
                    children_by_thread=new_c_map,
                    by_model=new_bm,
                    child_message_ids=merged_c_mids,
                )
                changed = True
            elif merged_c_mids != h_tr.child_message_ids:
                h_tr.child_message_ids = merged_c_mids

    rem_c_idxs = [c_idx for c_idx in range(len(c_turns)) if c_idx not in used_c_idxs]
    if not rem_c_idxs:
        return new_turns, changed

    unmetered_comp_idxs = [
        i for i, tr in enumerate(new_turns) if not tr.metered and tr.status == "completed"
    ]
    used_h_idxs: Set[int] = set()

    # Step 2a: Pair any remaining JSONL turn that spans local midnight with its unmetered
    # completed Hub turn when it falls causally within [prev_h_dt - 2s, h_dt + 2s] (up to 7200s)
    # and there is no same-day unmetered Hub turn on the JSONL turn's date.
    unmet_dates = {_turn_local_date(new_turns[i], target_tz) for i in unmetered_comp_idxs}
    still_rem_c_idxs: List[int] = []
    last_unmet_h_idx = -1
    for c_idx in rem_c_idxs:
        ct = c_turns[c_idx]
        c_date = _turn_local_date(ct, target_tz)
        c_dt = _parse_iso_dt(ct.created_at)
        if c_date in unmet_dates or c_dt is None:
            still_rem_c_idxs.append(c_idx)
            continue
        win_cands: List[Tuple[float, int]] = []
        for h_idx in unmetered_comp_idxs:
            if h_idx <= last_unmet_h_idx or h_idx in used_h_idxs:
                continue
            h_dt = _parse_iso_dt(new_turns[h_idx].created_at)
            prev_h_dt = _parse_iso_dt(new_turns[h_idx - 1].created_at) if h_idx > 0 else None
            if h_dt is not None:
                delta_s = (h_dt - c_dt).total_seconds()
                if -2.0 <= delta_s <= 7200.0 and (
                    prev_h_dt is None or (c_dt - prev_h_dt).total_seconds() > -2.0
                ):
                    win_cands.append((abs(delta_s), h_idx))
        if win_cands:
            best_h_idx = min(win_cands)[1]
            used_h_idxs.add(best_h_idx)
            last_unmet_h_idx = best_h_idx
            old_tr = new_turns[best_h_idx]
            new_turns[best_h_idx] = _clone_claude_turn(
                ct,
                turn_id=old_tr.turn_id,
                sequence=old_tr.sequence,
                created_at=old_tr.created_at or ct.created_at,
                status=old_tr.status,
                model=old_tr.model or ct.model or default_model,
            )
            changed = True
        else:
            still_rem_c_idxs.append(c_idx)

    unmet_by_date: Dict[Any, List[int]] = {}
    for h_idx in unmetered_comp_idxs:
        if h_idx not in used_h_idxs:
            d = _turn_local_date(new_turns[h_idx], target_tz)
            unmet_by_date.setdefault(d, []).append(h_idx)

    rem_c_by_date: Dict[Any, List[int]] = {}
    for c_idx in still_rem_c_idxs:
        d = _turn_local_date(c_turns[c_idx], target_tz)
        rem_c_by_date.setdefault(d, []).append(c_idx)

    unmatched_dated_c_idxs: List[int] = []

    # Step 2b: Pair remaining JSONL turns ONLY with unmetered completed Hub turns on the SAME local date
    for d_key, c_list in rem_c_by_date.items():
        h_list = [i for i in unmet_by_date.get(d_key, []) if i not in used_h_idxs]
        if not h_list and d_key is None:
            h_list = [i for i in unmetered_comp_idxs if i not in used_h_idxs]
        if not h_list:
            unmatched_dated_c_idxs.extend(c_list)
            continue
        used_h_idxs.update(h_list)
        if len(c_list) == len(h_list):
            for c_idx, h_idx in zip(c_list, h_list):
                ct = c_turns[c_idx]
                old_tr = new_turns[h_idx]
                new_turns[h_idx] = _clone_claude_turn(
                    ct,
                    turn_id=old_tr.turn_id,
                    sequence=old_tr.sequence,
                    created_at=old_tr.created_at or ct.created_at,
                    status=old_tr.status,
                    model=old_tr.model or ct.model or default_model,
                )
                changed = True
        else:
            day_m, day_c = _CountersAccum(), _CountersAccum()
            day_mod = default_model
            day_threads: Dict[str, Tuple[_CountersAccum, Optional[str]]] = {}
            day_bm: Dict[str, Tuple[_CountersAccum, _CountersAccum]] = {}
            for c_idx in c_list:
                ct_item = c_turns[c_idx]
                day_m.add_accum(ct_item.main_usage)
                day_c.add_accum(ct_item.child_usage)
                day_mod = day_mod or ct_item.model
                for th_id, th_val in ct_item.children_by_thread.items():
                    prev_th = day_threads.get(th_id)
                    day_threads[th_id] = (
                        (_sum_acc(prev_th[0], th_val[0]), th_val[1] or prev_th[1])
                        if prev_th
                        else (_sum_acc(th_val[0]), th_val[1])
                    )
                fb_mk = ct_item.model or default_model or "claude (unspecified)"
                bm_items = (
                    list(ct_item.by_model.items())
                    if ct_item.by_model
                    else [(fb_mk, (ct_item.main_usage, ct_item.child_usage))]
                )
                for mk, (m_p, c_p) in bm_items:
                    p_m, p_c = day_bm.get(mk, (_CountersAccum(), _CountersAccum()))
                    day_bm[mk] = (_sum_acc(p_m, m_p), _sum_acc(p_c, c_p))
            n_h = len(h_list)
            rem_m, rem_c = day_m, day_c
            rem_bm: Dict[str, Tuple[_CountersAccum, _CountersAccum]] = {
                mk: (_sum_acc(mv[0]), _sum_acc(mv[1])) for mk, mv in day_bm.items()
            }
            for pos_i, h_idx in enumerate(h_list):
                is_last = pos_i == n_h - 1
                pm = rem_m if is_last else _scale_accum(day_m, 1.0 / n_h)
                pc = rem_c if is_last else _scale_accum(day_c, 1.0 / n_h)
                rem_m = rem_m.subtract_accum(pm)
                rem_c = rem_c.subtract_accum(pc)
                old_tr = new_turns[h_idx]
                tm = old_tr.model or day_mod or "claude (unspecified)"
                turn_bm: Dict[str, Tuple[_CountersAccum, _CountersAccum]] = {}
                for mk, (tot_mp, tot_cp) in day_bm.items():
                    r_mp, r_cp = rem_bm[mk]
                    s_mp = r_mp if is_last else _scale_accum(tot_mp, 1.0 / n_h)
                    s_cp = r_cp if is_last else _scale_accum(tot_cp, 1.0 / n_h)
                    rem_bm[mk] = (r_mp.subtract_accum(s_mp), r_cp.subtract_accum(s_cp))
                    if s_mp.is_nonzero() or s_cp.is_nonzero():
                        turn_bm[mk] = (s_mp, s_cp)
                if not turn_bm:
                    turn_bm = {tm: (_sum_acc(pm), _sum_acc(pc))}
                new_turns[h_idx] = _TurnUsageRecord(
                    turn_id=old_tr.turn_id,
                    sequence=old_tr.sequence,
                    created_at=old_tr.created_at,
                    status=old_tr.status,
                    provider="claude",
                    model=tm,
                    metered=True,
                    main_usage=pm,
                    child_usage=pc,
                    children_by_thread=dict(day_threads) if is_last else {},
                    by_model=turn_bm,
                )
                changed = True

    # Step 3: For any remaining JSONL turns whose local date had NO matching unmetered Hub turn,
    # append them with their own JSONL timestamp so their local date is never moved to another day.
    if unmatched_dated_c_idxs:
        next_seq = (new_turns[-1].sequence + 1) if new_turns else 0
        for c_idx in unmatched_dated_c_idxs:
            ct = c_turns[c_idx]
            new_turns.append(
                _clone_claude_turn(ct, sequence=next_seq, model=ct.model or default_model)
            )
            next_seq += 1
            changed = True

    return new_turns, changed


def _index_codex_jsonls() -> Dict[str, Path]:
    if time.monotonic() - _CODEX_JSONL_INDEX_CACHE[0] >= 15.0 or not _CODEX_JSONL_INDEX_CACHE[1]:
        compute_local_enrichment_fingerprint()
    return _CODEX_JSONL_INDEX_CACHE[1]


def _read_codex_jsonl_cumulative(agent_sid: str) -> Optional[Dict[str, Any]]:
    by_sid = _index_codex_jsonls()
    jf = by_sid.get(agent_sid)
    if jf is None or not jf.is_file():
        return None
    try:
        mtime_ns, sz, crc = _file_sig(jf)
    except OSError:
        return None
    cached = _CODEX_SESSION_USAGE_CACHE.get(agent_sid)
    if cached is not None and cached[0] == mtime_ns and cached[1] == sz and cached[2] == crc:
        return cached[3]
    last_u = _parse_codex_jsonl_tail(jf, sz)
    _CODEX_SESSION_USAGE_CACHE[agent_sid] = (mtime_ns, sz, crc, last_u)
    return last_u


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
    rotated_by_sid = _match_unreferenced_maso_sessions(
        session_meta, enriched_streams, maso_session_usage, maso_session_models
    )

    for sid, meta in session_meta.items():
        prov = meta["provider"]
        agent_sid = meta.get("agent_session_id")
        sd = enriched_streams.get(sid) or enriched_streams.get(f"terminal-tab-{meta['chat_id']}")
        raw_turns = list(sd.turns) if sd else []

        if prov == "maso" and (
            (isinstance(agent_sid, str) and agent_sid in maso_session_usage)
            or sid in rotated_by_sid
        ):
            eff_model = meta["model"]
            for tr in raw_turns:
                if tr.model and eff_model is None:
                    eff_model = tr.model
            rot_list = rotated_by_sid.get(sid, [])
            if not rot_list and isinstance(agent_sid, str) and agent_sid in maso_session_usage:
                rec_main, rec_child = _CountersAccum(), _CountersAccum()
                for tr in raw_turns:
                    if tr.metered:
                        rec_main.add_accum(tr.main_usage)
                        rec_child.add_accum(tr.child_usage)
                maso_tot_dict = maso_session_usage[agent_sid]
                maso_tot_acc = _CountersAccum()
                maso_tot_acc.add_dict(maso_tot_dict, source="maso")
                recorded_tot = _sum_acc(rec_main, rec_child)
                delta_acc = maso_tot_acc.subtract_accum(recorded_tot)
                if delta_acc.is_nonzero():
                    resolved_mod = (
                        eff_model
                        or maso_session_models.get(agent_sid)
                        or str(maso_tot_dict.get("model") or "maso (session total)")
                    )
                    meta["model"] = meta["model"] or resolved_mod
                    unmetered_idxs = [
                        i
                        for i, tr in enumerate(raw_turns)
                        if not tr.metered
                        and tr.status == "completed"
                        and _turn_local_date(tr, target_tz) is not None
                    ] or [
                        i
                        for i, tr in enumerate(raw_turns)
                        if not tr.metered and _turn_local_date(tr, target_tz) is not None
                    ]
                    dated_comp_idxs = [
                        i
                        for i, tr in enumerate(raw_turns)
                        if tr.status == "completed" and _turn_local_date(tr, target_tz) is not None
                    ] or [
                        i
                        for i, tr in enumerate(raw_turns)
                        if _turn_local_date(tr, target_tz) is not None
                    ]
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
                        bf_date = None
                        for raw_ts in (
                            maso_tot_dict.get("date"),
                            maso_tot_dict.get("day"),
                            maso_tot_dict.get("timestamp"),
                            maso_tot_dict.get("updated_at"),
                            maso_session_dates.get(agent_sid),
                            meta.get("created_at"),
                        ):
                            if isinstance(raw_ts, str) and raw_ts.strip():
                                dt = _parse_iso_dt(raw_ts)
                                if dt is not None:
                                    bf_date = dt.astimezone(target_tz).date()
                                    break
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
                if isinstance(agent_sid, str) and agent_sid in maso_session_usage:
                    act_u = maso_session_usage[agent_sid]
                    _, _, act_ts, act_idx_mod = _read_maso_index_header(agent_sid)
                    if act_ts is None:
                        for r_ts in (
                            act_u.get("updated_at"),
                            act_u.get("timestamp"),
                            maso_session_dates.get(agent_sid),
                        ):
                            if isinstance(r_ts, str) and r_ts.strip():
                                dt = _parse_iso_dt(r_ts)
                                if dt is not None:
                                    act_ts = dt.timestamp()
                                    break
                    act_mod = (
                        eff_model
                        or maso_session_models.get(agent_sid)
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
                    if not s_acc.is_nonzero():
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
                    seg_rec = _CountersAccum()
                    for i in matched_idxs:
                        if cur_turns[i].metered:
                            seg_rec.add_accum(cur_turns[i].main_usage)
                            seg_rec.add_accum(cur_turns[i].child_usage)
                    seg_delta = s_acc.subtract_accum(seg_rec)
                    if not seg_delta.is_nonzero():
                        continue
                    unmet_in_seg = [
                        i
                        for i in matched_idxs
                        if not cur_turns[i].metered
                        and cur_turns[i].status == "completed"
                        and _turn_local_date(cur_turns[i], target_tz) is not None
                    ] or [
                        i
                        for i in matched_idxs
                        if not cur_turns[i].metered
                        and _turn_local_date(cur_turns[i], target_tz) is not None
                    ]
                    target_idxs = unmet_in_seg or [
                        i
                        for i in matched_idxs
                        if cur_turns[i].status == "completed"
                        and _turn_local_date(cur_turns[i], target_tz) is not None
                    ]
                    if target_idxs:
                        cur_turns = _distribute_to_turns(
                            cur_turns, target_idxs, seg_delta, "maso", s_m, add_to_existing=True
                        )
                    else:
                        c_iso = (
                            datetime.fromtimestamp(seg_ts, tz=timezone.utc).isoformat()
                            if seg_ts is not None
                            else meta.get("created_at")
                        )
                        cur_turns.append(
                            _TurnUsageRecord(
                                turn_id=f"maso-rot:{seg_asid}",
                                sequence=next_seq,
                                created_at=c_iso,
                                status="completed",
                                provider="maso",
                                model=s_m,
                                metered=True,
                                main_usage=seg_delta,
                                child_usage=_CountersAccum(),
                                children_by_thread={},
                                by_model={s_m: (_sum_acc(seg_delta), _CountersAccum())},
                            )
                        )
                        next_seq += 1
                enriched_streams[sid] = _StreamUsageData(
                    sd.stream_name if sd else sid,
                    sid,
                    cur_turns,
                    (
                        cur_turns[-1].created_at
                        if cur_turns
                        else (sd.last_created_at if sd else None)
                    ),
                )
                meta["supplemented_maso"] = True

        elif prov == "cursor" and isinstance(agent_sid, str) and agent_sid:
            unmetered_comp_idxs = [
                i for i, tr in enumerate(raw_turns) if not tr.metered and tr.status == "completed"
            ]
            if unmetered_comp_idxs:
                used_tok = _read_cursor_store_summary(agent_sid)
                if used_tok > 0:
                    rec_acc = _CountersAccum()
                    for tr in raw_turns:
                        if tr.metered:
                            rec_acc.add_accum(tr.main_usage)
                            rec_acc.add_accum(tr.child_usage)
                    rem_tot = max(0, used_tok - rec_acc.gross_total)
                    if rem_tot > 0:
                        delta_acc = _CountersAccum(
                            input=rem_tot,
                            uncached_input=rem_tot,
                            cached=0,
                            cache_write=0,
                            output=0,
                            reasoning=0,
                            total=rem_tot,
                            gross_total=rem_tot,
                        )
                        c_mod = meta["model"] or "cursor (default)"
                        meta["model"] = meta["model"] or c_mod
                        new_turns = _distribute_to_turns(
                            raw_turns, unmetered_comp_idxs, delta_acc, "cursor", c_mod
                        )
                        enriched_streams[sid] = _StreamUsageData(
                            sd.stream_name if sd else sid,
                            sid,
                            new_turns,
                            sd.last_created_at if sd else None,
                        )

        elif prov == "claude" and isinstance(agent_sid, str) and agent_sid:
            c_turns, sub_msgs, alias_to_tid = _read_claude_jsonl_turns(agent_sid, meta.get("model"))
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
                    _attach_claude_subagent_threads(
                        out_turns, sub_msgs, target_tz, meta.get("model"), alias_to_tid
                    )
                    if out_turns:
                        enriched_streams[sid] = _StreamUsageData(
                            sid, sid, out_turns, out_turns[-1].created_at
                        )
                else:
                    new_turns, turns_changed = _reconcile_claude_turns_with_jsonl(
                        raw_turns, c_turns, target_tz, meta.get("model")
                    )
                    subs_changed = _attach_claude_subagent_threads(
                        new_turns, sub_msgs, target_tz, meta.get("model"), alias_to_tid
                    )
                    if turns_changed or subs_changed:
                        enriched_streams[sid] = _StreamUsageData(
                            sd.stream_name if sd else sid,
                            sid,
                            new_turns,
                            (
                                new_turns[-1].created_at
                                if new_turns
                                else (sd.last_created_at if sd else None)
                            ),
                        )

        elif prov == "codex" and isinstance(agent_sid, str) and agent_sid:
            unmetered_idxs = [
                i
                for i, tr in enumerate(raw_turns)
                if not tr.metered
                and tr.status == "completed"
                and _turn_local_date(tr, target_tz) is not None
            ]
            if unmetered_idxs:
                cum_u = _read_codex_jsonl_cumulative(agent_sid)
                if cum_u is not None:
                    cum_acc = _CountersAccum()
                    cum_acc.add_dict(cum_u, source="codex")
                    rec_acc = _CountersAccum()
                    for tr in raw_turns:
                        if tr.metered:
                            rec_acc.add_accum(tr.main_usage)
                            rec_acc.add_accum(tr.child_usage)
                    delta_acc = cum_acc.subtract_accum(rec_acc)
                    if delta_acc.is_nonzero():
                        c_mod = (
                            meta.get("model")
                            or (cum_u.get("model") if isinstance(cum_u.get("model"), str) else None)
                            or "codex (default)"
                        )
                        meta["model"] = meta.get("model") or c_mod
                        new_turns = _distribute_to_turns(
                            raw_turns, unmetered_idxs, delta_acc, "codex", c_mod
                        )
                        enriched_streams[sid] = _StreamUsageData(
                            sd.stream_name if sd else sid,
                            sid,
                            new_turns,
                            sd.last_created_at if sd else None,
                        )

    return enriched_streams, maso_backfill_by_sid
