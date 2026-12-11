"""Persistent incremental sidecar rollup cache for read-only session timing analytics.

Never writes to Claude Hub's primary ``storage.sqlite3``. Instead, maintains a
disposable, collision-proof sidecar SQLite cache under ``<runtime_home>/cache/``
keyed by ``blake2s(stream_id, generation, max_sequence, zdict, last_event_body)``.
Streams that have not grown since the previous scan skip ``stream_events`` queries
and ``zlib`` unpacking completely—even across cold backend process restarts.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import sqlite3
import zlib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple, TypeVar

_TParsed = TypeVar("_TParsed")
_BUNDLE_INDEX_MEMO: contextvars.ContextVar[Optional[Dict[int, List["StreamIndexEntry"]]]] = (
    contextvars.ContextVar("_BUNDLE_INDEX_MEMO", default=None)
)


@contextmanager
def bundle_stream_index_scope() -> Iterator[None]:
    """Share one SQLite stream-index scan across overview/insights/compare in a bundle pass."""
    token = _BUNDLE_INDEX_MEMO.set({})
    try:
        yield
    finally:
        _BUNDLE_INDEX_MEMO.reset(token)


from ..models.schema_domains import session_timing as _st
from .local_storage import unpack
from .runtime_isolation import resolve_runtime_home
from .token_usage_helpers import _parse_iso_dt


@dataclass(frozen=True)
class StreamIndexEntry:
    stream_id: int
    stream_name: str
    generation: int
    dictionary: bytes
    max_seq: int
    fingerprint: str
    has_turn_events: bool
    last_created_at: Optional[str]
    last_agent_type: str
    # Tuple of (seq, turn_id, created_at_iso, agent_type, origin, is_human)
    turn_starts: Tuple[Tuple[int, str, str, str, str, bool], ...]


def compute_stream_fingerprint(
    stream_id: int, generation: int, max_seq: int, zdict: bytes, last_body: bytes
) -> str:
    h = hashlib.blake2s(digest_size=12)
    h.update(f"{stream_id}:{generation}:{max_seq}:".encode("ascii"))
    h.update(hashlib.blake2s(zdict, digest_size=8).digest())
    h.update(last_body)
    return h.hexdigest()


# Bumped whenever the distilled forensic payload grows, so cached streams are recomputed once
# instead of being served in a shape the analyzer no longer understands.
FORENSIC_DISTILL_VERSION = "3"


def _rollup_db_path(source_db_key: str) -> Path:
    digest = hashlib.blake2s(source_db_key.encode("utf-8"), digest_size=8).hexdigest()
    cache_dir = resolve_runtime_home() / "cache"
    return cache_dir / f"timing_rollups_v1_{digest}.sqlite3"


@contextmanager
def open_rollup_db(source_db_key: str) -> Iterator[Optional[sqlite3.Connection]]:
    """Open or initialize the sidecar rollup SQLite DB; yield None if unavailable."""
    target = _rollup_db_path(source_db_key)
    conn: Optional[sqlite3.Connection] = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(target), timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS stream_turn_index (
                stream_id INTEGER PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                has_turn_events INTEGER NOT NULL DEFAULT 1,
                last_created_at TEXT,
                last_agent_type TEXT NOT NULL DEFAULT '',
                starts_zblob BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS stream_parsed_cache (
                stream_id INTEGER NOT NULL,
                idle_threshold INTEGER NOT NULL,
                steer_hash TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                parsed_zblob BLOB NOT NULL,
                PRIMARY KEY (stream_id, idle_threshold, steer_hash)
            );
            CREATE TABLE IF NOT EXISTS stream_forensic_cache (
                stream_id INTEGER PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                forensic_zblob BLOB NOT NULL
            );
            """)
    except (OSError, sqlite3.Error):
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        yield None
        return

    try:
        yield conn
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _pack_json(obj: Any) -> bytes:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return zlib.compress(raw, level=1)


def _unpack_json(blob: bytes) -> Any:
    return json.loads(zlib.decompress(blob).decode("utf-8"))


def load_stream_index_fast(
    db: sqlite3.Connection,
    rollup_db: Optional[sqlite3.Connection],
    *,
    only_terminal_tabs: bool,
    resolve_turn_origin_fn: Callable[[Dict[str, Any]], Tuple[str, bool, Optional[str]]],
) -> List[StreamIndexEntry]:
    """Return turn-start index metadata for all non-empty streams in O(streams) index seeks."""
    memo = _BUNDLE_INDEX_MEMO.get()
    db_id = id(db)
    if memo is not None and db_id in memo:
        full_entries = memo[db_id]
        if only_terminal_tabs:
            return [e for e in full_entries if "terminal-tab-" in e.stream_name]
        return list(full_entries)
    scan_all = memo is not None or not only_terminal_tabs
    where_clause = "" if scan_all else "WHERE s.name LIKE '%terminal-tab-%'"
    try:
        raw_streams = db.execute(f"""
            SELECT s.id, s.name, s.generation, s.dictionary,
                   (SELECT e.sequence FROM stream_events e
                    WHERE e.name = s.id ORDER BY e.sequence DESC LIMIT 1) AS max_seq,
                   (SELECT e.body FROM stream_events e
                    WHERE e.name = s.id ORDER BY e.sequence DESC LIMIT 1) AS last_body
            FROM streams s
            {where_clause}
            ORDER BY s.id DESC
            """).fetchall()
    except sqlite3.Error:
        return []

    cached_map: Dict[int, Tuple[str, bool, Optional[str], str, bytes]] = {}
    if rollup_db is not None:
        try:
            for sid_c, fp_c, has_te_c, last_ts_c, last_prov_c, zblob_c in rollup_db.execute(
                "SELECT stream_id, fingerprint, has_turn_events, last_created_at, last_agent_type, starts_zblob "
                "FROM stream_turn_index"
            ).fetchall():
                cached_map[int(sid_c)] = (
                    str(fp_c),
                    bool(has_te_c),
                    str(last_ts_c) if last_ts_c is not None else None,
                    str(last_prov_c or ""),
                    bytes(zblob_c),
                )
        except sqlite3.Error:
            cached_map = {}

    entries: List[StreamIndexEntry] = []
    pending_upserts: List[Tuple[int, str, int, Optional[str], str, bytes]] = []

    for sid_r, sname_r, gen_r, zdict_r, max_seq_r, last_body_r in raw_streams:
        if max_seq_r is None or last_body_r is None:
            continue
        sid = int(sid_r)
        sname = str(sname_r)
        gen = int(gen_r or 0)
        zdict = bytes(zdict_r or b"")
        max_seq = int(max_seq_r)
        last_body = bytes(last_body_r)
        fp = compute_stream_fingerprint(sid, gen, max_seq, zdict, last_body)

        hit = cached_map.get(sid)
        if hit is not None and hit[0] == fp:
            try:
                raw_starts = _unpack_json(hit[4])
                starts_tuple = tuple(
                    (int(it[0]), str(it[1]), str(it[2]), str(it[3]), str(it[4]), bool(it[5]))
                    for it in raw_starts
                )
                entries.append(
                    StreamIndexEntry(
                        stream_id=sid,
                        stream_name=sname,
                        generation=gen,
                        dictionary=zdict,
                        max_seq=max_seq,
                        fingerprint=fp,
                        has_turn_events=hit[1],
                        last_created_at=hit[2],
                        last_agent_type=hit[3],
                        turn_starts=starts_tuple,
                    )
                )
                continue
            except Exception:
                pass

        # Cache miss: unpack last_body + turn_started rows for this stream
        try:
            lev = unpack(last_body, zdict)
        except Exception:
            continue
        if not isinstance(lev, dict):
            continue
        last_created = str(lev.get("created_at") or "") or None
        last_prov = str(lev.get("agent_type") or "").lower()

        ts_rows = db.execute(
            """SELECT sequence, turn_id, body FROM stream_events
               WHERE name = ? AND kind = 'turn_started'
               ORDER BY sequence ASC""",
            (sid,),
        ).fetchall()
        starts_list: List[Tuple[int, str, str, str, str, bool]] = []
        for seq_s, tid_s, body_s in ts_rows:
            if not tid_s:
                continue
            try:
                sev = unpack(bytes(body_s), zdict)
            except Exception:
                continue
            if not isinstance(sev, dict):
                continue
            c_iso = str(sev.get("created_at") or "")
            if not c_iso or _parse_iso_dt(c_iso) is None:
                continue
            s_prov = str(sev.get("agent_type") or "").lower()
            orig, is_hum, _ = resolve_turn_origin_fn(sev)
            starts_list.append((int(seq_s), str(tid_s), c_iso, s_prov, orig, bool(is_hum)))

        has_turn_ev = bool(ts_rows)
        if not has_turn_ev:
            tc_row = db.execute(
                "SELECT sequence, body FROM stream_events "
                "WHERE name = ? AND kind = 'turn_completed' ORDER BY sequence DESC LIMIT 1",
                (sid,),
            ).fetchone()
            if tc_row is not None:
                has_turn_ev = True
                try:
                    tcev = unpack(bytes(tc_row[1]), zdict)
                    if isinstance(tcev, dict) and tcev.get("created_at"):
                        last_created = str(tcev["created_at"])
                        if tcev.get("agent_type"):
                            last_prov = str(tcev["agent_type"]).lower()
                except Exception:
                    pass

        if rollup_db is not None:
            try:
                pending_upserts.append(
                    (
                        sid,
                        fp,
                        1 if has_turn_ev else 0,
                        last_created,
                        last_prov,
                        _pack_json(starts_list),
                    )
                )
            except Exception:
                pass

        entries.append(
            StreamIndexEntry(
                stream_id=sid,
                stream_name=sname,
                generation=gen,
                dictionary=zdict,
                max_seq=max_seq,
                fingerprint=fp,
                has_turn_events=has_turn_ev,
                last_created_at=last_created,
                last_agent_type=last_prov,
                turn_starts=tuple(starts_list),
            )
        )

    if rollup_db is not None and pending_upserts:
        try:
            with rollup_db:
                rollup_db.executemany(
                    """INSERT OR REPLACE INTO stream_turn_index
                       (stream_id, fingerprint, has_turn_events, last_created_at, last_agent_type, starts_zblob)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    pending_upserts,
                )
        except sqlite3.Error:
            pass

    if memo is not None:
        memo[db_id] = list(entries)
        if only_terminal_tabs:
            return [e for e in entries if "terminal-tab-" in e.stream_name]
    return entries


def steer_ids_hash(steer_ids: Optional[Set[str]]) -> str:
    if not steer_ids:
        return ""
    joined = "\n".join(sorted(steer_ids))
    return hashlib.blake2s(joined.encode("utf-8"), digest_size=8).hexdigest()


def serialize_parsed_stream(parsed: Any) -> bytes:
    payload = {
        "stream_name": parsed.stream_name,
        "session_id": parsed.session_id,
        "tab_id": parsed.tab_id,
        "provider": parsed.provider,
        "turns": [t.model_dump(mode="json") for t in parsed.turns],
        "step_waits_by_turn": parsed.step_waits_by_turn,
        "tool_samples_by_turn": {
            tid: [[s.name, s.category, s.duration_ms, s.failed] for s in samples]
            for tid, samples in parsed.tool_samples_by_turn.items()
        },
        "native_subthreads": {k: list(v) for k, v in parsed.native_subthreads.items()},
        "turnless_events": parsed.turnless_events,
        "non_monotonic_clamped": parsed.non_monotonic_clamped,
        "unclosed_turns": parsed.unclosed_turns,
        "unmatched_tool_starts": parsed.unmatched_tool_starts,
        "unmatched_tool_completions": parsed.unmatched_tool_completions,
        "unmatched_approvals": parsed.unmatched_approvals,
        "first_event_at": parsed.first_event_at.isoformat() if parsed.first_event_at else None,
        "last_event_at": parsed.last_event_at.isoformat() if parsed.last_event_at else None,
    }
    return _pack_json(payload)


def deserialize_parsed_stream(
    zblob: bytes,
    *,
    parsed_cls: Callable[..., _TParsed],
    tool_sample_cls: Any,
) -> _TParsed:
    d = _unpack_json(zblob)
    turns = [_st.TurnTimingRecord.model_validate(t) for t in d["turns"]]
    tool_samples = {
        tid: [
            tool_sample_cls(
                name=str(it[0]),
                category=it[1],
                duration_ms=int(it[2]),
                failed=bool(it[3]),
            )
            for it in items
        ]
        for tid, items in d["tool_samples_by_turn"].items()
    }
    subthreads = {k: (str(v[0]), int(v[1]), int(v[2])) for k, v in d["native_subthreads"].items()}
    first_dt = datetime.fromisoformat(d["first_event_at"]) if d.get("first_event_at") else None
    last_dt = datetime.fromisoformat(d["last_event_at"]) if d.get("last_event_at") else None
    return parsed_cls(
        stream_name=str(d["stream_name"]),
        session_id=str(d["session_id"]),
        tab_id=d.get("tab_id"),
        provider=str(d["provider"]),
        turns=turns,
        step_waits_by_turn={k: [int(x) for x in v] for k, v in d["step_waits_by_turn"].items()},
        tool_samples_by_turn=tool_samples,
        native_subthreads=subthreads,
        turnless_events=int(d["turnless_events"]),
        non_monotonic_clamped=int(d["non_monotonic_clamped"]),
        unclosed_turns=int(d["unclosed_turns"]),
        unmatched_tool_starts=int(d["unmatched_tool_starts"]),
        unmatched_tool_completions=int(d["unmatched_tool_completions"]),
        unmatched_approvals=int(d["unmatched_approvals"]),
        first_event_at=first_dt,
        last_event_at=last_dt,
    )


def load_forensic_turns_cached(
    db: sqlite3.Connection,
    rollup_db: Optional[sqlite3.Connection],
    *,
    stream_id: int,
    zbytes: bytes,
    fingerprint: str,
    extract_cmd_fn: Callable[[str, Any], str],
    extract_err_tail_fn: Callable[[Any], str],
    pending_writes: List[Tuple[int, str, bytes]],
    cached_forensic_fps: Dict[int, str],
    distill_version: str = FORENSIC_DISTILL_VERSION,
    exec_scan_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
) -> Dict[str, List[Tuple[int, str, str, Dict[str, Any]]]]:
    """Load slimmed per-turn forensic events for one stream, populating rollup cache on miss.

    The cache key carries ``distill_version`` on top of the content fingerprint, so widening the
    distilled payload recomputes each stream once instead of serving shapes the parser no longer
    understands. Unchanged streams still hit the cache and no full-disk rescan happens.
    """
    cache_fp = f"{distill_version}:{fingerprint}"
    if rollup_db is not None and cached_forensic_fps.get(stream_id) == cache_fp:
        try:
            row = rollup_db.execute(
                "SELECT forensic_zblob FROM stream_forensic_cache WHERE stream_id = ?",
                (stream_id,),
            ).fetchone()
            if row is not None:
                raw_dict = _unpack_json(bytes(row[0]))
                return {
                    tid: [(int(e[0]), str(e[1]), str(e[2]), dict(e[3])) for e in ev_list]
                    for tid, ev_list in raw_dict.items()
                }
        except Exception:
            pass

    rows = db.execute(
        """SELECT sequence, turn_id, kind, body FROM stream_events
           WHERE name = ?
             AND kind IN ('turn_started', 'turn_completed', 'tool_call_started',
                          'tool_call_completed', 'error', 'status')
           ORDER BY sequence ASC""",
        (stream_id,),
    ).fetchall()

    distilled: Dict[str, List[Tuple[int, str, str, Dict[str, Any]]]] = {}
    for seq_r, tid_r, kind_r, body_r in rows:
        if not tid_r:
            continue
        tid = str(tid_r)
        kind = str(kind_r)
        seq = int(seq_r)
        try:
            ev = unpack(bytes(body_r), zbytes)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        c_iso = str(ev.get("created_at") or "")
        if not c_iso or _parse_iso_dt(c_iso) is None:
            continue
        raw_p = ev.get("payload")
        p: Dict[str, Any] = raw_p if isinstance(raw_p, dict) else {}
        is_sub = bool(ev.get("subagent_thread") or p.get("subagent_thread"))
        meta: Dict[str, Any] = {}
        if ev.get("agent_type"):
            meta["agent_type"] = str(ev["agent_type"]).lower()
        if is_sub:
            meta["sub"] = True
        elif kind == "turn_started":
            meta["summary_chars"] = len(str(p.get("summary") or ""))
            meta["mode"] = str(p.get("mode") or "")
            att = p.get("attachments")
            meta["attachments"] = len(att) if isinstance(att, (list, tuple)) else 0
            tmeta = p.get("metadata")
            if isinstance(tmeta, dict):
                origin = tmeta.get("origin") or tmeta.get("source")
                if isinstance(origin, str) and origin.strip():
                    meta["origin"] = origin.strip()[:40]
                if tmeta.get("interrupted_turn_id"):
                    meta["interrupted_turn_id"] = str(tmeta["interrupted_turn_id"])[:80]
                if tmeta.get("restart_id"):
                    meta["restart_id"] = str(tmeta["restart_id"])[:80]
        elif kind == "tool_call_started":
            cid = str(
                ev.get("call_id") or p.get("tool_call_id") or p.get("call_id") or f"seq-{seq}"
            )
            tname = str(p.get("name") or p.get("tool_name") or "unknown")
            args = (
                p.get("args")
                if p.get("args") is not None
                else (p.get("arguments") or p.get("input") or {})
            )
            meta["cid"] = cid
            meta["tname"] = tname
            meta["cmd"] = extract_cmd_fn(tname, args)[:220]
            if exec_scan_fn is not None and tname.lower() in ("exec", "wait"):
                try:
                    scan = exec_scan_fn(args)
                except Exception:
                    scan = {}
                if scan:
                    meta["exec"] = scan
        elif kind == "tool_call_completed":
            cid = str(ev.get("call_id") or p.get("tool_call_id") or p.get("call_id") or "")
            tname = str(p.get("name") or p.get("tool_name") or "")
            cmd_fb = (
                extract_cmd_fn(tname or "unknown", p.get("args"))[:220] if p.get("args") else ""
            )
            is_err = bool(
                p.get("is_error")
                or p.get("error")
                or str(p.get("status", "")).lower()
                in ("error", "failed", "failure", "timed_out", "timeout")
            )
            err_tail = (
                extract_err_tail_fn(p.get("error") or p.get("result") or p.get("output"))[:220]
                if is_err
                else ""
            )
            meta["cid"] = cid
            if tname:
                meta["tname"] = tname
            if cmd_fb:
                meta["cmd"] = cmd_fb
            if is_err:
                meta["is_err"] = True
                if err_tail:
                    meta["err_tail"] = err_tail
                if tname.lower() in ("exec", "wait"):
                    wide = str(p.get("error") or p.get("result") or p.get("output") or "")
                    if wide:
                        meta["err_ctx"] = wide.strip()[-400:]
        elif kind == "error":
            meta["msg"] = str(p.get("message") or p.get("error") or "").strip()[:240]
        elif kind == "status":
            status_kind = str(p.get("provider_status") or "").strip()
            if status_kind:
                meta["pstatus"] = status_kind[:40]
            text = str(p.get("text") or "").strip()
            if text:
                meta["text"] = text[:200]
            if p.get("retry_count") is not None:
                try:
                    meta["retries"] = int(p["retry_count"])
                except (TypeError, ValueError):
                    pass
        elif kind == "turn_completed":
            meta["status"] = str(p.get("status") or "completed").lower()
            usage = p.get("usage")
            if isinstance(usage, dict):
                try:
                    meta["usage_input"] = int(usage.get("input") or 0)
                    meta["usage_cached"] = int(usage.get("cached") or 0)
                except (TypeError, ValueError):
                    pass

        distilled.setdefault(tid, []).append((seq, kind, c_iso, meta))

    if rollup_db is not None:
        try:
            # Store the versioned key the reader compares against, else every run misses.
            pending_writes.append((stream_id, cache_fp, _pack_json(distilled)))
        except Exception:
            pass

    return distilled
