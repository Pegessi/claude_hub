"""Provider-specific historical and local-store token usage enrichment helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import zlib
from dataclasses import dataclass
from datetime import date, datetime, timezone, tzinfo
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ..models.agent_stream import normalize_provider_usage
from .runtime_isolation import resolve_runtime_home
from .token_usage_helpers import (
    _CREATED_AT_RE,
    _MASO_INDEX_HEADER_CACHE,
    _MODEL_STR_RE,
    _REPORT_SID_RE,
    _TAB_ID_RE,
    _UPDATED_AT_RE,
    _clone_claude_turn,
    _CountersAccum,
    _distribute_to_turns,
    _extract_cursor_root_used_tokens,
    _extract_cursor_store_details,
    _match_unreferenced_maso_sessions,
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
_CURSOR_STORE_DETAILS_CACHE: Dict[
    str,
    Tuple[
        int,
        int,
        int,
        int,
        int,
        Optional[float],
        Optional[str],
        Optional[str],
        Dict[str, Tuple[Optional[float], Optional[str]]],
    ],
] = {}
_CLAUDE_JSONL_INDEX_CACHE: Tuple[float, Dict[str, Path], Dict[str, List[Path]]] = (0.0, {}, {})
_CLAUDE_FILE_MESSAGES_CACHE: Dict[
    str, Tuple[int, int, int, List["_ClaudeMessageUsage"], Dict[str, str]]
] = {}
_CLAUDE_FILE_HEADER_CACHE: Dict[str, Tuple[int, int, Optional[str], Optional[str]]] = {}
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
_CODEX_FILE_DETAILS_CACHE: Dict[
    str,
    Tuple[
        int,
        int,
        int,
        Optional[str],
        Optional[str],
        Optional[str],
        Optional[str],
        Optional[str],
        Optional[Dict[str, Any]],
        List[Tuple[str, _CountersAccum, Optional[str]]],
    ],
] = {}
_MASO_LOCAL_TU_CACHE: Tuple[int, int, Dict[str, Dict[str, Any]], Dict[str, str]] = (0, 0, {}, {})
_MASO_META_INDEX_CACHE: Tuple[
    int,
    int,
    Dict[str, Tuple[int, int, Optional[str], Optional[str], float, float, Optional[str], int]],
] = (0, 0, {})
_MASO_FILE_MESSAGES_CACHE: Dict[
    str, Tuple[int, int, List[Tuple[str, float, Optional[str], _CountersAccum]]]
] = {}


def _is_matching_home_scope() -> bool:
    """Return True when Path.home() belongs to the active runtime_home scope (production or fake_home test)."""
    try:
        home = Path.home().resolve(strict=False)
        r_home = resolve_runtime_home().resolve(strict=False)
        return r_home.parent == home or r_home.parent == home.parent or home in r_home.parents
    except Exception:
        return True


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
    """Compute a fast fingerprint over local Claude, Codex, Cursor, and MASO ledger files and refresh index caches."""
    global _CLAUDE_JSONL_INDEX_CACHE, _CODEX_JSONL_INDEX_CACHE, _CURSOR_STORE_INDEX_CACHE
    home = Path.home()
    now_mono = time.monotonic()
    now_ns = time.time_ns()
    h = hashlib.blake2b(str(home).encode("utf-8"), digest_size=12)

    claude_by_sid: Dict[str, Path] = {}
    claude_subs: Dict[str, List[Path]] = {}
    codex_by_sid: Dict[str, Path] = {}
    cursor_by_sid: Dict[str, Path] = {}

    if not _is_matching_home_scope():
        _CLAUDE_JSONL_INDEX_CACHE = (now_mono, claude_by_sid, claude_subs)
        _CODEX_JSONL_INDEX_CACHE = (now_mono, codex_by_sid)
        _CURSOR_STORE_INDEX_CACHE = (now_mono, cursor_by_sid)
        return h.hexdigest()

    def _tail_crc_if_needed(path_str: str, st: os.stat_result) -> int:
        if st.st_size <= 65536:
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
                    else:
                        codex_by_sid[p_obj.stem] = p_obj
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

    m_tu = home / ".maso" / "token_usage.json"
    if m_tu.is_file():
        try:
            st = m_tu.stat()
            crc = _tail_crc_if_needed(str(m_tu), st)
            h.update(f"m:{m_tu}:{st.st_mtime_ns}:{st.st_size}:{crc};".encode("utf-8"))
        except OSError:
            pass
    m_sdir = home / ".maso" / "sessions"
    if m_sdir.is_dir():
        try:
            with os.scandir(m_sdir) as it:
                s_dirs = sorted(
                    (e for e in it if e.is_dir(follow_symlinks=False)), key=lambda e: e.name
                )
            h.update(f"ms:{len(s_dirs)};".encode("utf-8"))
            scan_all = len(s_dirs) <= 250
            for d_ent in s_dirs:
                if not scan_all:
                    try:
                        if (
                            now_ns - d_ent.stat(follow_symlinks=False).st_mtime_ns
                            > 3_600_000_000_000
                        ):
                            continue
                    except OSError:
                        continue
                for fn in ("index.meta.json", "index.json", "archive.0.json"):
                    fp = Path(d_ent.path) / fn
                    if fp.is_file():
                        fst = fp.stat()
                        h.update(f"mf:{fp}:{fst.st_mtime_ns}:{fst.st_size};".encode("utf-8"))
        except OSError:
            pass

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
    if not _is_matching_home_scope():
        return {}
    if time.monotonic() - _CURSOR_STORE_INDEX_CACHE[0] >= 15.0 or not _CURSOR_STORE_INDEX_CACHE[1]:
        compute_local_enrichment_fingerprint()
    return _CURSOR_STORE_INDEX_CACHE[1]


def _read_cursor_store_details_cached(
    agent_sid: str,
) -> Tuple[
    int,
    Optional[float],
    Optional[str],
    Optional[str],
    Dict[str, Tuple[Optional[float], Optional[str]]],
]:
    stores = _index_cursor_stores()
    db_p = stores.get(agent_sid)
    if db_p is None or not db_p.is_file():
        return 0, None, None, None, {}
    try:
        mtime_ns, sz, crc = _file_sig(db_p)
        wal_p = db_p.with_name("store.db-wal")
        wal_ns = wal_p.stat().st_mtime_ns if wal_p.exists() else 0
    except OSError:
        return 0, None, None, None, {}
    cache_key = f"{db_p}:{agent_sid}"
    cached = _CURSOR_STORE_DETAILS_CACHE.get(cache_key)
    if (
        cached is not None
        and cached[0] == mtime_ns
        and cached[1] == wal_ns
        and cached[2] == sz
        and cached[3] == crc
    ):
        return cached[4], cached[5], cached[6], cached[7], cached[8]

    used_tok, created_ts, model, parent_id, sub_states = _extract_cursor_store_details(db_p)
    _CURSOR_STORE_DETAILS_CACHE[cache_key] = (
        mtime_ns,
        wal_ns,
        sz,
        crc,
        used_tok,
        created_ts,
        model,
        parent_id,
        sub_states,
    )
    _CURSOR_SESSION_USAGE_CACHE[agent_sid] = (mtime_ns, wal_ns, sz, crc, used_tok)
    return used_tok, created_ts, model, parent_id, sub_states


def _read_cursor_store_summary(agent_sid: str) -> int:
    return _read_cursor_store_details_cached(agent_sid)[0]


def _build_cursor_children_by_parent() -> Dict[str, List[str]]:
    stores = _index_cursor_stores()
    children_by_parent: Dict[str, List[str]] = {}
    for sid in stores:
        _, _, _, parent_id, _ = _read_cursor_store_details_cached(sid)
        if parent_id and parent_id != sid:
            children_by_parent.setdefault(parent_id, []).append(sid)
    return children_by_parent


def _index_claude_jsonls() -> Tuple[Dict[str, Path], Dict[str, List[Path]]]:
    if not _is_matching_home_scope():
        return {}, {}
    if time.monotonic() - _CLAUDE_JSONL_INDEX_CACHE[0] >= 15.0 or (
        not _CLAUDE_JSONL_INDEX_CACHE[1] and not _CLAUDE_JSONL_INDEX_CACHE[2]
    ):
        compute_local_enrichment_fingerprint()
    return _CLAUDE_JSONL_INDEX_CACHE[1], _CLAUDE_JSONL_INDEX_CACHE[2]


def _read_claude_file_header(jf: Path) -> Tuple[Optional[str], Optional[str]]:
    try:
        st = jf.stat()
        mtime_ns, sz = st.st_mtime_ns, st.st_size
    except OSError:
        return None, None
    key = str(jf)
    cached = _CLAUDE_FILE_HEADER_CACHE.get(key)
    if cached is not None and cached[0] == mtime_ns and cached[1] == sz:
        return cached[2], cached[3]
    tid: Optional[str] = None
    sid: Optional[str] = None
    try:
        with jf.open("rb") as f:
            head = f.read(65536).decode("utf-8", errors="replace")
        m_tab = _TAB_ID_RE.search(head)
        if m_tab:
            tid = m_tab.group(1)
        m_sess = _REPORT_SID_RE.search(head)
        if m_sess:
            sid = m_sess.group(1)
    except OSError:
        pass
    _CLAUDE_FILE_HEADER_CACHE[key] = (mtime_ns, sz, tid, sid)
    return tid, sid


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
                tur_u_raw: Optional[Dict[str, Any]] = None
                if isinstance(tur, dict):
                    raw_ta = tur.get("agentId") or tur.get("agent_id")
                    if isinstance(raw_ta, str) and raw_ta.strip():
                        tur_aid = raw_ta.strip()
                    if isinstance(tur.get("usage"), dict):
                        tur_u_raw = tur["usage"]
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
                        if tur_u_raw is not None:
                            u_in = dict(tur_u_raw)
                            if eff_model and "model" not in u_in:
                                u_in["model"] = eff_model
                            tur_norm = normalize_provider_usage(u_in, "claude")
                            if tur_norm is not None:
                                tur_acc = _CountersAccum()
                                tur_acc.add_dict(tur_norm, source="claude")
                                if tur_acc.is_nonzero():
                                    clean_aid = (tur_aid or t_uid).removeprefix("agent-")
                                    tur_mkey = f"tur:{clean_aid}"
                                    tur_mod = (
                                        (
                                            tur_norm.get("model")
                                            if isinstance(tur_norm.get("model"), str)
                                            else None
                                        )
                                        or eff_model
                                        or "claude (unspecified)"
                                    )
                                    tur_rec = _ClaudeMessageUsage(
                                        thread_id=t_uid,
                                        message_id=tur_mkey,
                                        turn_index=turn_idx,
                                        timestamp=ts_str or cur_ts or fallback_ts,
                                        model=tur_mod,
                                        usage=tur_norm,
                                        accum=tur_acc,
                                        file_thread_id=f"agent-{clean_aid}",
                                    )
                                    if tur_mkey not in by_key:
                                        key_order.append(tur_mkey)
                                    by_key[tur_mkey] = tur_rec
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

    # Keep per-message timestamps on standalone subagents/*.jsonl so local-date grouping
    # is evaluated in `target_tz` (not UTC `timestamp[:10]`).
    sub_msgs_all: List[_ClaudeMessageUsage] = []
    sub_file_stems_with_msgs: Set[str] = set()
    sub_canon_tids_with_msgs: Set[str] = set()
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
        if any(sm.accum.is_nonzero() for sm in f_msgs):
            sub_file_stems_with_msgs.add(sub_jf.stem)
            if canon_tid:
                sub_canon_tids_with_msgs.add(canon_tid)
        sub_msgs_all.extend(f_msgs)

    # Drop synthetic `tur:` toolUseResult fallback records if the subagent already has
    # real assistant messages in either `main_msgs` or `subagents/agent-*.jsonl`.
    inline_sub_tids = {
        m.thread_id
        for m in main_msgs
        if m.thread_id and not (m.message_id or "").startswith("tur:")
    }
    filtered_main_msgs: List[_ClaudeMessageUsage] = []
    for m in main_msgs:
        if (m.message_id or "").startswith("tur:"):
            if (
                (m.thread_id and m.thread_id in inline_sub_tids)
                or (m.thread_id and m.thread_id in sub_canon_tids_with_msgs)
                or (m.file_thread_id and m.file_thread_id in sub_file_stems_with_msgs)
            ):
                continue
        filtered_main_msgs.append(m)

    turns_by_idx: Dict[int, List[_ClaudeMessageUsage]] = {}
    for m in filtered_main_msgs:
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
                    tab_id=t_rec.tab_id,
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
            mk = st_mod or t_rec.model or default_model or "claude (unspecified)"
            if t_rec.by_model:
                new_bm = {k: (_sum_acc(v[0]), _sum_acc(v[1])) for k, v in t_rec.by_model.items()}
            elif t_rec.main_usage.is_nonzero() or t_rec.child_usage.is_nonzero():
                base_mk = t_rec.model or default_model or mk
                new_bm = {base_mk: (_sum_acc(t_rec.main_usage), _sum_acc(t_rec.child_usage))}
            else:
                new_bm = {}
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
                tab_id=t_rec.tab_id,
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
    """Reconcile Hub stream turns with parsed Claude JSONL turns by causal timestamp and local date."""
    new_turns = list(raw_turns)
    if not c_turns:
        return new_turns, False

    changed = False
    jsonl_total_main = _CountersAccum()
    for ct in c_turns:
        jsonl_total_main.add_accum(ct.main_usage)

    rec_total_main = _CountersAccum()
    for tr in new_turns:
        if tr.metered:
            rec_total_main.add_accum(tr.main_usage)

    # Deduplicate consecutive identical main_usage emissions when Hub emitted two
    # TURN_COMPLETED events for a single JSONL turn (e.g. `rec_total_main - dup == jsonl_total_main`).
    if len(new_turns) > len(c_turns) and rec_total_main.gross_total > jsonl_total_main.gross_total:
        for idx in range(1, len(new_turns)):
            cur_tr, prev_tr = new_turns[idx], new_turns[idx - 1]
            if (
                cur_tr.metered
                and prev_tr.metered
                and cur_tr.main_usage.gross_total > 0
                and cur_tr.main_usage.gross_total == prev_tr.main_usage.gross_total
                and cur_tr.main_usage.input == prev_tr.main_usage.input
                and cur_tr.main_usage.output == prev_tr.main_usage.output
                and rec_total_main.subtract_accum(cur_tr.main_usage).gross_total
                == jsonl_total_main.gross_total
            ):
                new_bm = {
                    mk: (_CountersAccum(), _sum_acc(mv[1]))
                    for mk, mv in cur_tr.by_model.items()
                    if mv[1].is_nonzero()
                }
                new_turns[idx] = _TurnUsageRecord(
                    turn_id=cur_tr.turn_id,
                    sequence=cur_tr.sequence,
                    created_at=cur_tr.created_at,
                    status=cur_tr.status,
                    provider="claude",
                    model=cur_tr.model,
                    metered=cur_tr.child_usage.is_nonzero(),
                    main_usage=_CountersAccum(),
                    child_usage=cur_tr.child_usage,
                    children_by_thread=cur_tr.children_by_thread,
                    by_model=new_bm,
                    child_message_ids=cur_tr.child_message_ids,
                    tab_id=cur_tr.tab_id,
                )
                rec_total_main = rec_total_main.subtract_accum(cur_tr.main_usage)
                changed = True
                break

    used_c_idxs: Set[int] = set()
    metered_hub_idxs = [i for i, tr in enumerate(new_turns) if tr.metered]

    # If all JSONL main tokens are already accounted for across multiple metered Hub turns
    # (e.g. 16 metered Hub turns vs 1 collapsed multi-message JSONL turn), mark collapsed
    # JSONL turns whose main_usage is already covered so Step 1/Step 3 never duplicate them.
    main_already_covered = (
        len(metered_hub_idxs) > len(c_turns)
        and rec_total_main.gross_total >= jsonl_total_main.gross_total
    )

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
                if delta_s < -2.0:
                    continue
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
            rem_headroom = jsonl_total_main.subtract_accum(rec_total_main)
            cand_m_delta = ct.main_usage.subtract_accum(h_tr.main_usage)
            use_m = (
                not main_already_covered
                and ct.main_usage.gross_total > h_tr.main_usage.gross_total
                and cand_m_delta.gross_total <= rem_headroom.gross_total
            )
            use_c = eff_c.gross_total > h_tr.child_usage.gross_total or len(new_c_map) > len(
                h_tr.children_by_thread
            )
            if use_m or use_c:
                if use_m:
                    rec_total_main.add_accum(cand_m_delta)
                new_m = _sum_acc(ct.main_usage) if use_m else _sum_acc(h_tr.main_usage)
                new_c = eff_c if use_c else _sum_acc(h_tr.child_usage)
                m_bm = ct.by_model if (use_m and ct.by_model) else h_tr.by_model
                new_bm = {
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
                    tab_id=h_tr.tab_id,
                )
                changed = True
            elif merged_c_mids != h_tr.child_message_ids:
                h_tr.child_message_ids = merged_c_mids

    if main_already_covered:
        return new_turns, changed

    rem_c_idxs = [c_idx for c_idx in range(len(c_turns)) if c_idx not in used_c_idxs]
    if not rem_c_idxs:
        return new_turns, changed

    unmetered_comp_idxs = [
        i for i, tr in enumerate(new_turns) if not tr.metered and tr.status == "completed"
    ] or [i for i, tr in enumerate(new_turns) if not tr.metered]
    used_h_idxs: Set[int] = set()

    # Step 2a: Pair any remaining JSONL turn that spans local midnight with its unmetered
    # Hub turn when it falls causally within [prev_h_dt - 2s, h_dt + 2s] (up to 7200s)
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

    # Step 2b: Pair remaining JSONL turns with unmetered Hub turns on the SAME local date
    # using causal timestamp windows (never count-equality guessing).
    for d_key, c_list in rem_c_by_date.items():
        h_list = [i for i in unmet_by_date.get(d_key, []) if i not in used_h_idxs]
        if not h_list and d_key is None:
            h_list = [i for i in unmetered_comp_idxs if i not in used_h_idxs]
        if not h_list:
            unmatched_dated_c_idxs.extend(c_list)
            continue
        used_h_idxs.update(h_list)
        assigned_c_by_h: Dict[int, List[int]] = {h_i: [] for h_i in h_list}
        for c_idx in c_list:
            ct = c_turns[c_idx]
            c_dt = _parse_iso_dt(ct.created_at)
            chosen_h = h_list[-1]
            if c_dt is not None:
                for h_i in h_list:
                    h_dt = _parse_iso_dt(new_turns[h_i].created_at)
                    if h_dt is not None and (h_dt - c_dt).total_seconds() >= -2.0:
                        chosen_h = h_i
                        break
            assigned_c_by_h[chosen_h].append(c_idx)

        nonempty_h = [h_i for h_i in h_list if assigned_c_by_h[h_i]]
        if len(nonempty_h) == 1 and len(h_list) > 1:
            # Distribute same-day aggregated usage across the same-day unmetered Hub turns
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
                    tab_id=old_tr.tab_id,
                )
                changed = True
        else:
            for h_idx, c_group in assigned_c_by_h.items():
                if not c_group:
                    continue
                old_tr = new_turns[h_idx]
                if len(c_group) == 1:
                    ct = c_turns[c_group[0]]
                    new_turns[h_idx] = _clone_claude_turn(
                        ct,
                        turn_id=old_tr.turn_id,
                        sequence=old_tr.sequence,
                        created_at=old_tr.created_at or ct.created_at,
                        status=old_tr.status,
                        model=old_tr.model or ct.model or default_model,
                    )
                    new_turns[h_idx].tab_id = old_tr.tab_id
                else:
                    gm, gc = _CountersAccum(), _CountersAccum()
                    g_mod = old_tr.model or default_model
                    g_threads: Dict[str, Tuple[_CountersAccum, Optional[str]]] = {}
                    g_bm: Dict[str, Tuple[_CountersAccum, _CountersAccum]] = {}
                    g_mids: Dict[str, Set[str]] = {}
                    for c_i in c_group:
                        ct_i = c_turns[c_i]
                        gm.add_accum(ct_i.main_usage)
                        gc.add_accum(ct_i.child_usage)
                        g_mod = g_mod or ct_i.model
                        for th_id, th_v in ct_i.children_by_thread.items():
                            p_th = g_threads.get(th_id)
                            g_threads[th_id] = (
                                (_sum_acc(p_th[0], th_v[0]), th_v[1] or p_th[1])
                                if p_th
                                else (_sum_acc(th_v[0]), th_v[1])
                            )
                        for th_id, mset in ct_i.child_message_ids.items():
                            g_mids.setdefault(th_id, set()).update(mset)
                        for mk, (m_p, c_p) in ct_i.by_model.items():
                            p_m, p_c = g_bm.get(mk, (_CountersAccum(), _CountersAccum()))
                            g_bm[mk] = (_sum_acc(p_m, m_p), _sum_acc(p_c, c_p))
                    new_turns[h_idx] = _TurnUsageRecord(
                        turn_id=old_tr.turn_id,
                        sequence=old_tr.sequence,
                        created_at=old_tr.created_at,
                        status=old_tr.status,
                        provider="claude",
                        model=g_mod,
                        metered=True,
                        main_usage=gm,
                        child_usage=gc,
                        children_by_thread=g_threads,
                        by_model=g_bm,
                        child_message_ids=g_mids,
                        tab_id=old_tr.tab_id,
                    )
                changed = True

    # Step 3: Append any remaining JSONL turns whose local date had NO matching unmetered Hub turn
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


def _read_maso_session_messages(
    asid: str,
    *,
    min_ts: float = 0.0,
    exclude_mids: Optional[Set[str]] = None,
) -> List[Tuple[str, float, Optional[str], _CountersAccum]]:
    from .token_usage_local_stores import _read_maso_session_messages as _impl

    return _impl(asid, min_ts=min_ts, exclude_mids=exclude_mids)


def _index_maso_sessions_meta() -> (
    Dict[str, Tuple[int, int, Optional[str], Optional[str], float, float, Optional[str], int]]
):
    from .token_usage_local_stores import _index_maso_sessions_meta as _impl

    return _impl()


def _read_codex_file_details(codex_sid: str) -> Any:
    from .token_usage_local_stores import _read_codex_file_details as _impl

    return _impl(codex_sid)


def enrich_session_streams_and_backfill(
    session_meta: Dict[str, Dict[str, Any]],
    streams_by_session: Dict[str, _StreamUsageData],
    maso_session_usage: Dict[str, Dict[str, Any]],
    maso_session_models: Dict[str, str],
    maso_session_dates: Dict[str, str],
    target_tz: tzinfo,
) -> Tuple[Dict[str, _StreamUsageData], Dict[str, Tuple[_CountersAccum, str, Optional[Any], bool]]]:
    from .token_usage_local_stores import enrich_session_streams_and_backfill as _impl

    return _impl(
        session_meta,
        streams_by_session,
        maso_session_usage,
        maso_session_models,
        maso_session_dates,
        target_tz,
    )


def _load_local_maso_token_usage() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    global _MASO_LOCAL_TU_CACHE
    if not _is_matching_home_scope():
        return {}, {}
    tu_p = Path.home() / ".maso" / "token_usage.json"
    if not tu_p.is_file():
        return {}, {}
    try:
        st = tu_p.stat()
        mtime_ns, sz = st.st_mtime_ns, st.st_size
    except OSError:
        return {}, {}
    if _MASO_LOCAL_TU_CACHE[0] == mtime_ns and _MASO_LOCAL_TU_CACHE[1] == sz:
        return _MASO_LOCAL_TU_CACHE[2], _MASO_LOCAL_TU_CACHE[3]
    usage_by_sid: Dict[str, Dict[str, Any]] = {}
    models_by_sid: Dict[str, str] = {}
    try:
        doc = json.loads(tu_p.read_text(encoding="utf-8", errors="replace"))
        by_sess = doc.get("by_session") if isinstance(doc, dict) else None
        if isinstance(by_sess, dict):
            for s_id, ent in by_sess.items():
                if not isinstance(s_id, str) or not s_id or not isinstance(ent, dict):
                    continue
                norm = normalize_provider_usage(ent, "maso")
                if norm is not None:
                    for ts_k in ("updated_at", "timestamp", "date", "day"):
                        if isinstance(ent.get(ts_k), str) and ent[ts_k].strip():
                            norm[ts_k] = ent[ts_k].strip()
                    usage_by_sid[s_id] = norm
                    if isinstance(norm.get("model"), str) and norm["model"].strip():
                        models_by_sid[s_id] = norm["model"].strip()
    except Exception:
        return {}, {}
    _MASO_LOCAL_TU_CACHE = (mtime_ns, sz, usage_by_sid, models_by_sid)
    return usage_by_sid, models_by_sid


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
