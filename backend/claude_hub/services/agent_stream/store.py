"""Indexed SQLite event persistence, with one-time legacy JSONL import.

Sequences remain stable through lossless compression and raw-history paging.
STATE_ROOT is resolved at call time to preserve isolated runtime ownership.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import threading
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from itertools import groupby
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, TypeVar

from ...models import AgentStreamEvent, AgentStreamEventPage, AgentStreamEventType
from ..local_storage import (
    _json_bytes,
    connection,
    delete_document,
    document_exists,
    pack,
    read_document,
    storage_location,
    unpack,
    write_document,
)
from .efficiency_projection import EfficiencyProjection, read_efficiency_projection_sync
from .history import (
    ConversationHistoryIndex,
    conversation_event_visible,
    replay_tool_identity,
)

_COMPACTABLE_HISTORY_TYPES = frozenset(
    {AgentStreamEventType.TEXT_DELTA, AgentStreamEventType.THINKING_DELTA}
)
_HISTORY_CHUNK_COUNT_KEY = "_history_chunk_count"
_IOResult = TypeVar("_IOResult")


async def _complete_io(operation: Callable[..., _IOResult], *args: Any) -> _IOResult:
    """Join disk work before releasing its owner's locks, even on cancellation.

    Cancellation cannot stop a thread. Keep the caller alive until the operation
    settles so lifecycle teardown cannot clear/reuse its path while it can still
    write. A disk error takes precedence over cancellation; callers invalidate
    derived state on either outcome before releasing their locks.
    """
    task = asyncio.create_task(asyncio.to_thread(operation, *args))
    cancellation: Optional[asyncio.CancelledError] = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancellation = cancellation or exc
    result = task.result()
    if cancellation is not None:
        raise cancellation
    return result


class TurnLifecycleState(str, Enum):
    """Durable lifecycle state for one stable Hub turn id."""

    NOT_STARTED = "not_started"
    UNFINISHED = "unfinished"
    TERMINAL = "terminal"


@dataclass(frozen=True)
class TurnLifecycleSnapshot:
    """One consistent scan of an expected turn and the latest orphan."""

    state: TurnLifecycleState
    latest_unfinished: Optional[AgentStreamEvent]


@dataclass(frozen=True)
class ReplyExcerpt:
    """Newest assistant text, plus the identity of the file it came from.

    ``mtime_ns``/``size`` let the caller reuse this excerpt on every status
    poll until the stream actually grows, so the inbox never rescans history.
    ``written_at`` is the write time **only** when the text belongs to the
    newest turn; a fallback to an earlier turn's answer leaves it ``None`` so a
    row cannot claim an old reply landed "just now".
    """

    text: str
    written_at: Optional[datetime]
    mtime_ns: int
    size: int


@dataclass(frozen=True)
class StreamSummary:
    """Bounded cached projection of one stream's latest reply, activity, and delivery MRs."""

    excerpt: Optional[ReplyExcerpt]
    last_activity_at: Optional[datetime]
    assistant_mr_urls: Tuple[str, ...] = ()
    has_delivery_mutation: bool = False
    max_sequence: int = -1


# A reply excerpt only needs the trailing slice of the stream. Scanning this
# much from EOF covers the final answer of any realistic turn without ever
# parsing the whole log per poll.
_REPLY_EXCERPT_SCAN_BYTES = 128 * 1024
_REPLY_EXCERPT_MAX_CHARS = 160
_REPLY_EXCERPT_MAX_COLLECTED = 4096
_STREAM_SUMMARY_CACHE_MAX = 2048
_MUTATION_TOOL_NAMES = frozenset({"Edit", "Write", "MultiEdit", "StrReplace", "NotebookEdit"})
_DELIVERY_SHELL_MARKERS = ("git push", "mr create", "mr update", "git commit", "worktree add")
_STREAM_SUMMARY_CACHE_LOCK = threading.Lock()
_STREAM_SUMMARY_CACHE: OrderedDict[Tuple[str, str], Tuple[str, int, int, StreamSummary]] = (
    OrderedDict()
)


def _stream_summary_cache_get(
    cache_key: Tuple[str, str],
) -> Optional[Tuple[str, int, int, StreamSummary]]:
    with _STREAM_SUMMARY_CACHE_LOCK:
        cached = _STREAM_SUMMARY_CACHE.get(cache_key)
        if cached is not None:
            _STREAM_SUMMARY_CACHE.move_to_end(cache_key)
        return cached


def _stream_summary_cache_put(
    cache_key: Tuple[str, str],
    entry: Tuple[str, int, int, StreamSummary],
) -> None:
    with _STREAM_SUMMARY_CACHE_LOCK:
        _STREAM_SUMMARY_CACHE[cache_key] = entry
        _STREAM_SUMMARY_CACHE.move_to_end(cache_key)
        while len(_STREAM_SUMMARY_CACHE) > _STREAM_SUMMARY_CACHE_MAX:
            _STREAM_SUMMARY_CACHE.popitem(last=False)


def _stream_summary_cache_pop(cache_key: Tuple[str, str]) -> None:
    with _STREAM_SUMMARY_CACHE_LOCK:
        _STREAM_SUMMARY_CACHE.pop(cache_key, None)


def read_reply_excerpt(path: Path, max_chars: int, max_scan_bytes: int) -> Optional[ReplyExcerpt]:
    """Bounded tail scan of one session stream, blocking by design.

    Callers run this off the event loop (``asyncio.to_thread`` or the manager's
    status worker): it reads and JSON-parses up to ``max_scan_bytes``.
    """
    try:
        stat_result = path.stat()
    except OSError:
        return None
    size = stat_result.st_size
    raw = b""
    try:
        with path.open("rb") as handle:
            if size > max_scan_bytes:
                # Start one byte early so a mid-line seek is dropped below.
                handle.seek(size - max_scan_bytes - 1)
                handle.readline()  # discard the partial first line
            else:
                handle.seek(0)
            raw = handle.read()
    except OSError:
        return None

    # Walk the scanned window forward and remember the newest turn that
    # produced readable text. A forward pass is what makes the fallbacks work:
    # a turn that announced itself but wrote no text yet leaves the previous
    # turn's answer as the newest excerpt, and narration before a tool call is
    # dropped in favour of the answer after it.
    turn_id: Optional[str] = None
    pieces: List[str] = []
    # (text, the turn that produced it) so ``written_at`` can stay honest.
    best: Optional[tuple[str, str]] = None
    last_started: Optional[str] = None
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        event_turn = event.get("turn_id")
        if not isinstance(event_turn, str):
            continue
        if kind == "turn_started":
            last_started = event_turn
            if pieces and turn_id is not None:
                best = ("".join(pieces), turn_id)
            turn_id = event_turn
            pieces = []
            continue
        if event_turn != turn_id:
            continue
        if kind == "text_delta":
            payload = event.get("payload")
            text = payload.get("text") if isinstance(payload, dict) else None
            if isinstance(text, str) and text:
                pieces.append(text)
                if sum(len(piece) for piece in pieces) >= _REPLY_EXCERPT_MAX_COLLECTED:
                    # Past the readable budget: keep only the newest segment.
                    pieces = [text]
        elif kind == "tool_call_completed" and pieces:
            # Text before the last tool call is narration; the answer after it
            # is what the user wants to read in a row.
            pieces = []
    if pieces and turn_id is not None:
        best = ("".join(pieces), turn_id)
    if best is None:
        return None
    newest, source_turn = best
    text = " ".join(newest.split())
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    # The fallback case (a turn that started but wrote nothing yet) keeps the
    # previous answer's text but must not borrow the newest write's timestamp.
    is_newest_turn = last_started is not None and source_turn == last_started
    return ReplyExcerpt(
        text=text,
        written_at=(
            datetime.fromtimestamp(stat_result.st_mtime, tz=timezone.utc)
            if is_newest_turn
            else None
        ),
        mtime_ns=stat_result.st_mtime_ns,
        size=size,
    )


def _parse_event_utc(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def _summarize_sqlite_events(
    tail_events: List[Dict[str, Any]],
    completed_events: List[Dict[str, Any]],
    tool_events: List[Dict[str, Any]],
    *,
    max_chars: int,
    generation: int,
    max_seq: int,
) -> StreamSummary:
    from ..mr_status_cache import extract_codebase_mr_urls

    turn_id: Optional[str] = None
    pieces: List[str] = []
    turn_written_at: Optional[datetime] = None
    best: Optional[Tuple[str, str, Optional[datetime]]] = None
    last_started: Optional[str] = None
    last_activity_at: Optional[datetime] = None

    for event in tail_events:
        kind = event.get("type")
        created_at = _parse_event_utc(event.get("created_at"))
        if created_at is not None and kind in {
            "turn_started",
            "turn_completed",
            "text_delta",
            "tool_call_started",
            "tool_call_completed",
        }:
            if last_activity_at is None or created_at > last_activity_at:
                last_activity_at = created_at
        event_turn = event.get("turn_id")
        if not isinstance(event_turn, str) or not event_turn:
            continue
        if kind == "turn_started":
            last_started = event_turn
            if pieces and turn_id is not None:
                best = ("".join(pieces), turn_id, turn_written_at)
            turn_id = event_turn
            pieces = []
            turn_written_at = None
            continue
        if turn_id is None:
            # Tail window started mid-turn; adopt this turn until a newer turn_started appears.
            turn_id = event_turn
            last_started = event_turn
        if event_turn != turn_id:
            continue
        payload = event.get("payload")
        payload_dict = payload if isinstance(payload, dict) else {}
        if kind == "text_delta":
            text = payload_dict.get("text")
            if isinstance(text, str) and text:
                pieces.append(text)
                if created_at is not None:
                    turn_written_at = created_at
                if sum(len(piece) for piece in pieces) >= _REPLY_EXCERPT_MAX_COLLECTED:
                    pieces = [text]
        elif kind == "tool_call_completed" and pieces:
            pieces = []
        elif kind == "turn_completed" and not pieces:
            assistant_text = payload_dict.get("assistant_text")
            if isinstance(assistant_text, str) and assistant_text.strip():
                pieces = [assistant_text]
                if created_at is not None:
                    turn_written_at = created_at

    if pieces and turn_id is not None:
        best = ("".join(pieces), turn_id, turn_written_at)

    excerpt: Optional[ReplyExcerpt] = None
    if best is not None:
        newest, source_turn, source_at = best
        collapsed = " ".join(newest.split())
        if collapsed:
            if len(collapsed) > max_chars:
                collapsed = collapsed[: max_chars - 1].rstrip() + "…"
            is_newest_turn = last_started is None or source_turn == last_started
            excerpt = ReplyExcerpt(
                text=collapsed,
                written_at=source_at if is_newest_turn else None,
                mtime_ns=generation,
                size=max(0, max_seq),
            )

    mr_texts: List[str] = []
    for comp in completed_events:
        comp_at = _parse_event_utc(comp.get("created_at"))
        if comp_at is not None and (last_activity_at is None or comp_at > last_activity_at):
            last_activity_at = comp_at
        payload = comp.get("payload")
        if isinstance(payload, dict):
            atxt = payload.get("assistant_text")
            if isinstance(atxt, str) and atxt:
                mr_texts.append(atxt)
    assistant_mr_urls = tuple(extract_codebase_mr_urls(mr_texts))

    has_mutation = False
    for tool_ev in tool_events:
        payload = tool_ev.get("payload")
        if not isinstance(payload, dict):
            continue
        name = str(payload.get("name") or "")
        if name in _MUTATION_TOOL_NAMES:
            has_mutation = True
            break
        if name in {"Bash", "Shell"}:
            args_blob = json.dumps(payload.get("args") or {}, ensure_ascii=False).lower()
            if any(marker in args_blob for marker in _DELIVERY_SHELL_MARKERS):
                has_mutation = True
                break

    return StreamSummary(
        excerpt=excerpt,
        last_activity_at=last_activity_at,
        assistant_mr_urls=assistant_mr_urls,
        has_delivery_mutation=has_mutation,
        max_sequence=max_seq,
    )


def read_stream_summary_sync(
    path: Path,
    max_chars: int = _REPLY_EXCERPT_MAX_CHARS,
    max_scan_bytes: int = _REPLY_EXCERPT_SCAN_BYTES,
) -> Optional[StreamSummary]:
    """Read a cached SQLite stream summary, falling back to legacy JSONL only when unmigrated."""
    db_file, logical_name = storage_location(path)
    cache_key = (str(db_file), logical_name)
    if db_file.exists():
        try:
            with connection(path) as db:
                db.execute("BEGIN")
                row = db.execute(
                    "SELECT id, generation FROM streams WHERE name=?",
                    (logical_name,),
                ).fetchone()
                if row is not None:
                    stream_id, generation = int(row[0]), int(row[1])
                    max_seq = int(
                        db.execute(
                            "SELECT coalesce(max(sequence), -1) FROM stream_events WHERE name=?",
                            (stream_id,),
                        ).fetchone()[0]
                    )
                    cached = _stream_summary_cache_get(cache_key)
                    if (
                        cached is not None
                        and cached[0] == "sqlite"
                        and cached[1] == generation
                        and cached[2] == max_seq
                    ):
                        return cached[3]
                    if max_seq < 0:
                        empty = StreamSummary(excerpt=None, last_activity_at=None, max_sequence=-1)
                        _stream_summary_cache_put(cache_key, ("sqlite", generation, max_seq, empty))
                        return empty
                    dict_row = db.execute(
                        "SELECT dictionary FROM streams WHERE id=?",
                        (stream_id,),
                    ).fetchone()
                    dictionary = bytes(dict_row[0]) if dict_row is not None else b""
                    tail_rows = db.execute(
                        "SELECT body FROM stream_events WHERE name=? ORDER BY sequence DESC LIMIT 200",
                        (stream_id,),
                    ).fetchall()
                    comp_rows = db.execute(
                        "SELECT body FROM stream_events WHERE name=? AND kind='turn_completed' "
                        "ORDER BY sequence DESC LIMIT 12",
                        (stream_id,),
                    ).fetchall()
                    tool_rows = db.execute(
                        "SELECT body FROM stream_events WHERE name=? AND kind='tool_call_started' "
                        "ORDER BY sequence DESC LIMIT 120",
                        (stream_id,),
                    ).fetchall()
                    tail_events = [unpack(r[0], dictionary) for r in reversed(tail_rows)]
                    comp_events = [unpack(r[0], dictionary) for r in comp_rows]
                    tool_events = [unpack(r[0], dictionary) for r in tool_rows]
                    summary = _summarize_sqlite_events(
                        tail_events,
                        comp_events,
                        tool_events,
                        max_chars=max_chars,
                        generation=generation,
                        max_seq=max_seq,
                    )
                    _stream_summary_cache_put(cache_key, ("sqlite", generation, max_seq, summary))
                    return summary
        except OSError:
            pass

    try:
        stat_result = path.stat()
    except OSError:
        _stream_summary_cache_pop(cache_key)
        return None
    cached = _stream_summary_cache_get(cache_key)
    if (
        cached is not None
        and cached[0] == "jsonl"
        and cached[1] == stat_result.st_mtime_ns
        and cached[2] == stat_result.st_size
    ):
        return cached[3]
    legacy_excerpt = read_reply_excerpt(path, max_chars, max_scan_bytes)
    summary = StreamSummary(
        excerpt=legacy_excerpt,
        last_activity_at=legacy_excerpt.written_at if legacy_excerpt is not None else None,
        max_sequence=-1,
    )
    _stream_summary_cache_put(
        cache_key,
        (
            "jsonl",
            stat_result.st_mtime_ns,
            stat_result.st_size,
            summary,
        ),
    )
    return summary if legacy_excerpt is not None else None


_TURN_COMPLETED_CACHE: Dict[Tuple[str, str], Tuple[int, int, Optional[str]]] = {}
_TURN_COMPLETED_CACHE_MAX = 512


def read_latest_turn_completed_batch_sync(
    paths_by_key: Dict[str, Path],
) -> Tuple[Dict[str, Optional[str]], List[str]]:
    """Batch-read newest ``turn_completed`` timestamps in one SQLite snapshot per DB.

    Returns ``(resolved_by_key, legacy_unimported_keys)``. Unimported legacy JSONL
    files are returned in ``legacy_unimported_keys`` so the async caller can run
    the standard one-time import path for those rare entries.
    """
    resolved: Dict[str, Optional[str]] = {}
    legacy_unimported: List[str] = []
    if not paths_by_key:
        return resolved, legacy_unimported

    grouped: Dict[Path, List[Tuple[str, Path, str]]] = {}
    parent_locations: Dict[Path, Tuple[Path, str]] = {}
    for item_key, path in paths_by_key.items():
        parent = path.parent
        cached_parent = parent_locations.get(parent)
        if cached_parent is None:
            db_file, logical_name = storage_location(path)
            suffix = f"/{path.name}"
            if logical_name.endswith(suffix):
                parent_locations[parent] = (db_file, logical_name[: -len(suffix)])
        else:
            db_file = cached_parent[0]
            logical_name = f"{cached_parent[1]}/{path.name}"
        grouped.setdefault(db_file, []).append((item_key, path, logical_name))

    for db_file, entries in grouped.items():
        if not db_file.exists():
            for item_key, path, _ in entries:
                if path.exists():
                    legacy_unimported.append(item_key)
                else:
                    resolved[item_key] = None
            continue
        try:
            with connection(entries[0][1]) as db:
                db.execute("BEGIN")
                by_logical: Dict[str, Tuple[int, int, bytes]] = {}
                logical_names = [logical_name for _, _, logical_name in entries]
                for offset in range(0, len(logical_names), 500):
                    chunk = logical_names[offset : offset + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    for name_str, sid, gen, zdict in db.execute(
                        f"SELECT name, id, generation, dictionary FROM streams WHERE name IN ({placeholders})",
                        chunk,
                    ):
                        by_logical[str(name_str)] = (int(sid), int(gen), bytes(zdict))

                present_entries: List[Tuple[str, str, int, int, bytes]] = []
                for item_key, path, logical_name in entries:
                    stream_info = by_logical.get(logical_name)
                    if stream_info is None:
                        if path.exists():
                            legacy_unimported.append(item_key)
                        else:
                            resolved[item_key] = None
                    else:
                        present_entries.append(
                            (item_key, logical_name, stream_info[0], stream_info[1], stream_info[2])
                        )

                if not present_entries:
                    continue

                # Point queries on idx stream_kind(name, kind, sequence) seek straight to each stream's newest completion.
                max_comp_by_sid: Dict[int, int] = {}
                for _, _, sid, _, _ in present_entries:
                    row = db.execute(
                        "SELECT max(sequence) FROM stream_events WHERE name=? AND kind='turn_completed'",
                        (sid,),
                    ).fetchone()
                    if row is not None and row[0] is not None:
                        max_comp_by_sid[sid] = int(row[0])

                db_key = str(db_file)
                for item_key, logical_name, sid, generation, dictionary in present_entries:
                    comp_seq = max_comp_by_sid.get(sid)
                    if comp_seq is None:
                        resolved[item_key] = None
                        continue
                    cache_key = (db_key, logical_name)
                    cached = _TURN_COMPLETED_CACHE.get(cache_key)
                    if cached is not None and cached[0] == generation and cached[1] == comp_seq:
                        resolved[item_key] = cached[2]
                        continue
                    body_row = db.execute(
                        "SELECT body FROM stream_events WHERE name=? AND sequence=?",
                        (sid, comp_seq),
                    ).fetchone()
                    completed_at = (
                        str(unpack(body_row[0], dictionary)["created_at"])
                        if body_row is not None
                        else None
                    )
                    if len(_TURN_COMPLETED_CACHE) >= _TURN_COMPLETED_CACHE_MAX:
                        _TURN_COMPLETED_CACHE.pop(next(iter(_TURN_COMPLETED_CACHE)), None)
                    _TURN_COMPLETED_CACHE[cache_key] = (generation, comp_seq, completed_at)
                    resolved[item_key] = completed_at
        except OSError:
            for item_key, _, _ in entries:
                if item_key not in resolved:
                    legacy_unimported.append(item_key)

    return resolved, legacy_unimported


def read_stream_summaries_batch_sync(
    paths_by_key: Dict[str, Path],
    max_chars: int = _REPLY_EXCERPT_MAX_CHARS,
    max_scan_bytes: int = _REPLY_EXCERPT_SCAN_BYTES,
) -> Dict[str, Optional[StreamSummary]]:
    """Batch-read cached SQLite stream summaries in one connection per database."""
    results: Dict[str, Optional[StreamSummary]] = {}
    if not paths_by_key:
        return results

    grouped: Dict[Path, List[Tuple[str, Path, str]]] = {}
    parent_locations: Dict[Path, Tuple[Path, str]] = {}
    for item_key, path in paths_by_key.items():
        parent = path.parent
        cached_parent = parent_locations.get(parent)
        if cached_parent is None:
            db_file, logical_name = storage_location(path)
            suffix = f"/{path.name}"
            if logical_name.endswith(suffix):
                parent_locations[parent] = (db_file, logical_name[: -len(suffix)])
        else:
            db_file = cached_parent[0]
            logical_name = f"{cached_parent[1]}/{path.name}"
        grouped.setdefault(db_file, []).append((item_key, path, logical_name))

    for db_file, entries in grouped.items():
        fallback_entries: List[Tuple[str, Path, str]] = []
        db_key = str(db_file)
        if db_file.exists():
            try:
                with connection(entries[0][1]) as db:
                    db.execute("BEGIN")
                    by_logical: Dict[str, Tuple[int, int]] = {}
                    logical_names = [logical_name for _, _, logical_name in entries]
                    for offset in range(0, len(logical_names), 500):
                        chunk = logical_names[offset : offset + 500]
                        placeholders = ",".join("?" for _ in chunk)
                        for name_str, sid, gen in db.execute(
                            f"SELECT name, id, generation FROM streams WHERE name IN ({placeholders})",
                            chunk,
                        ):
                            by_logical[str(name_str)] = (int(sid), int(gen))

                    missed: List[Tuple[str, Tuple[str, str], int, int, int]] = []
                    for item_key, path, logical_name in entries:
                        stream_info = by_logical.get(logical_name)
                        if stream_info is None:
                            fallback_entries.append((item_key, path, logical_name))
                            continue
                        stream_id, generation = stream_info
                        # Point query on PRIMARY KEY(name, sequence) seeks directly to the right-most leaf.
                        max_seq = int(
                            db.execute(
                                "SELECT coalesce(max(sequence), -1) FROM stream_events WHERE name=?",
                                (stream_id,),
                            ).fetchone()[0]
                        )
                        cache_key = (db_key, logical_name)
                        cached = _stream_summary_cache_get(cache_key)
                        if (
                            cached is not None
                            and cached[0] == "sqlite"
                            and cached[1] == generation
                            and cached[2] == max_seq
                        ):
                            results[item_key] = cached[3]
                            continue
                        if max_seq < 0:
                            empty = StreamSummary(
                                excerpt=None, last_activity_at=None, max_sequence=-1
                            )
                            _stream_summary_cache_put(
                                cache_key, ("sqlite", generation, max_seq, empty)
                            )
                            results[item_key] = empty
                            continue
                        missed.append((item_key, cache_key, stream_id, generation, max_seq))

                    if missed:
                        dict_by_sid: Dict[int, bytes] = {}
                        missed_sids = list({sid for _, _, sid, _, _ in missed})
                        for offset in range(0, len(missed_sids), 500):
                            sid_chunk = missed_sids[offset : offset + 500]
                            placeholders = ",".join("?" for _ in sid_chunk)
                            for sid_val, zdict in db.execute(
                                f"SELECT id, dictionary FROM streams WHERE id IN ({placeholders})",
                                sid_chunk,
                            ):
                                dict_by_sid[int(sid_val)] = bytes(zdict)

                        for item_key, cache_key, stream_id, generation, max_seq in missed:
                            dictionary = dict_by_sid.get(stream_id, b"")
                            tail_rows = db.execute(
                                "SELECT body FROM stream_events WHERE name=? ORDER BY sequence DESC LIMIT 200",
                                (stream_id,),
                            ).fetchall()
                            comp_rows = db.execute(
                                "SELECT body FROM stream_events WHERE name=? AND kind='turn_completed' "
                                "ORDER BY sequence DESC LIMIT 12",
                                (stream_id,),
                            ).fetchall()
                            tool_rows = db.execute(
                                "SELECT body FROM stream_events WHERE name=? AND kind='tool_call_started' "
                                "ORDER BY sequence DESC LIMIT 120",
                                (stream_id,),
                            ).fetchall()
                            tail_events = [unpack(r[0], dictionary) for r in reversed(tail_rows)]
                            comp_events = [unpack(r[0], dictionary) for r in comp_rows]
                            tool_events = [unpack(r[0], dictionary) for r in tool_rows]
                            summary = _summarize_sqlite_events(
                                tail_events,
                                comp_events,
                                tool_events,
                                max_chars=max_chars,
                                generation=generation,
                                max_seq=max_seq,
                            )
                            _stream_summary_cache_put(
                                cache_key, ("sqlite", generation, max_seq, summary)
                            )
                            results[item_key] = summary
            except OSError:
                fallback_entries = list(entries)
        else:
            fallback_entries = list(entries)

        for item_key, path, logical_name in fallback_entries:
            if item_key in results:
                continue
            cache_key = (db_key, logical_name)
            try:
                stat_result = path.stat()
            except OSError:
                _stream_summary_cache_pop(cache_key)
                results[item_key] = None
                continue
            cached = _stream_summary_cache_get(cache_key)
            if (
                cached is not None
                and cached[0] == "jsonl"
                and cached[1] == stat_result.st_mtime_ns
                and cached[2] == stat_result.st_size
            ):
                results[item_key] = cached[3]
                continue
            legacy_excerpt = read_reply_excerpt(path, max_chars, max_scan_bytes)
            summary = StreamSummary(
                excerpt=legacy_excerpt,
                last_activity_at=(
                    legacy_excerpt.written_at if legacy_excerpt is not None else None
                ),
                max_sequence=-1,
            )
            _stream_summary_cache_put(
                cache_key,
                (
                    "jsonl",
                    stat_result.st_mtime_ns,
                    stat_result.st_size,
                    summary,
                ),
            )
            results[item_key] = summary if legacy_excerpt is not None else None

    return results


def compact_history_events(events: List[AgentStreamEvent]) -> List[AgentStreamEvent]:
    """Collapse adjacent historical text deltas without changing semantics.

    Live delivery is already coalesced, but older logs created before that
    optimization can contain thousands of tiny deltas.  Returning those rows
    individually makes Chat cold-start pay for thousands of JSON objects and
    reducer iterations even though adjacent rows render as one text part.

    Keep the first event's identity and concatenate only the same fields used
    by the live coalescer.  The page cursor remains the raw durable cursor, so
    callers can resume live delivery without rewriting the append-only log.
    """

    def payload_text(event: AgentStreamEvent) -> str:
        value = event.payload.get("text", "")
        return value if isinstance(value, str) else ""

    def history_chunk_count(event: AgentStreamEvent) -> int:
        value = event.payload.get(_HISTORY_CHUNK_COUNT_KEY, 1)
        return value if type(value) is int and value > 0 else 1

    compacted: List[AgentStreamEvent] = []
    for event in events:
        previous = compacted[-1] if compacted else None
        if (
            previous is not None
            and event.type in _COMPACTABLE_HISTORY_TYPES
            and previous.type == event.type
            and previous.turn_id == event.turn_id
            and previous.message_id == event.message_id
            and previous.run_epoch == event.run_epoch
            and previous.payload.get("plan") == event.payload.get("plan")
            and previous.payload.get("plan_kind") == event.payload.get("plan_kind")
            and previous.payload.get("snapshot") is not True
            and event.payload.get("snapshot") is not True
        ):
            payload = dict(previous.payload)
            payload["text"] = payload_text(previous) + payload_text(event)
            payload[_HISTORY_CHUNK_COUNT_KEY] = history_chunk_count(previous) + history_chunk_count(
                event
            )
            compacted[-1] = previous.model_copy(update={"payload": payload})
        else:
            compacted.append(event)
    return compacted


def _state_root() -> Path:
    """Resolve STATE_ROOT from workspace_manager at call time."""
    wm = importlib.import_module("claude_hub.services.workspace_manager")
    return Path(wm.STATE_ROOT)


class AgentStreamStore:
    """Indexed, losslessly compressed SQLite events with legacy JSONL import."""

    def __init__(self, workspace_id: str, session_id: str) -> None:
        self.workspace_id = workspace_id
        self.session_id = session_id
        self._dir = _state_root() / workspace_id / "agent_streams"
        self._path = self._dir / f"{session_id}.jsonl"
        self._lock = asyncio.Lock()
        self._read_lock = asyncio.Lock()
        self._history = ConversationHistoryIndex()
        self._dictionary = b""

    @property
    def path(self) -> Path:
        # Logical identity also anchors isolated cleanup and legacy cursors.
        return self._path

    @property
    def cursor_path(self) -> Path:
        return self._path.with_name(self._path.stem + ".cursor.json")

    def _insert(self, db: Any, name: int, event: AgentStreamEvent) -> None:
        identity = replay_tool_identity(event)
        replay = (
            not event.turn_id
            and identity
            and db.execute(
                "SELECT 1 FROM stream_events WHERE name=? AND identity=? AND turn_id IS NOT NULL LIMIT 1",
                (name, identity),
            ).fetchone()
        )
        db.execute(
            "INSERT INTO stream_events VALUES (?,?,?,?,?,?,?)",
            (
                name,
                event.stream_sequence,
                event.turn_id,
                event.type.value,
                int(conversation_event_visible(event) and not replay),
                identity,
                pack(
                    event.model_dump(mode="json", exclude_defaults=True, exclude_none=True),
                    self._dictionary,
                ),
            ),
        )

    def _database(self) -> Any:
        return connection(self._path)

    def _import(self, db: Any) -> int:
        _, logical_name = storage_location(self._path)
        row = db.execute(
            "SELECT id,dictionary FROM streams WHERE name=?", (logical_name,)
        ).fetchone()
        if row:
            self._dictionary = row[1]
            return int(row[0])
        self._dictionary = self.session_id.encode()
        if self._path.exists():
            with self._path.open("rb") as source:
                self._dictionary = source.read(32768)
        name = int(
            db.execute(
                "INSERT INTO streams(name,dictionary) VALUES (?,?)",
                (logical_name, self._dictionary),
            ).lastrowid
        )
        # Caller owns BEGIN IMMEDIATE; events, malformed evidence and completion
        # marker commit together. Sources are untouched for recovery/export.
        if self._path.exists():
            with self._path.open("rb") as handle:
                for number, line in enumerate(handle, 1):
                    if not line.strip():
                        continue
                    try:
                        event = AgentStreamEvent.model_validate_json(line)
                        if event.stream_sequence < 0:
                            raise ValueError("missing durable stream sequence")
                        self._insert(db, name, event)
                    except (ValueError, __import__("sqlite3").IntegrityError):
                        db.execute(
                            "INSERT INTO stream_errors VALUES (?,?,?)",
                            (name, number, line),
                        )
        return name

    @contextmanager
    def _read_database(self) -> Iterator[Tuple[Any, int]]:
        """Use WAL read snapshots; reserve the writer only for first import."""
        _, logical_name = storage_location(self._path)
        with self._database() as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT id,dictionary FROM streams WHERE name=?", (logical_name,)
            ).fetchone()
            if row is None:
                if self._path.exists():
                    db.rollback()
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        name = self._import(db)
                    db.execute("BEGIN")
                else:
                    name = -1
                    self._dictionary = b""
            else:
                name = int(row[0])
                self._dictionary = row[1]
            yield db, name

    def iter_events(
        self,
        since: int = -1,
        limit: int | None = None,
        turn_id: str | None = None,
        through: int | None = None,
        kind: str | None = None,
    ) -> Iterator[AgentStreamEvent]:
        with self._read_database() as (db, name):
            query = "SELECT body FROM stream_events WHERE name=? AND sequence>?"
            args: List[Any] = [name, since]
            for column, value in (("turn_id", turn_id), ("kind", kind)):
                if value is not None:
                    query += f" AND {column}=?"
                    args.append(value)
            if through is not None:
                query += " AND sequence<=?"
                args.append(through)
            query += " ORDER BY sequence"
            if limit is not None:
                query += " LIMIT ?"
                args.append(limit)
            for (body,) in db.execute(query, args):
                yield AgentStreamEvent.model_validate(unpack(body, self._dictionary))

    def _read_rows(
        self,
        since: int = -1,
        limit: int | None = None,
        turn_id: str | None = None,
        through: int | None = None,
        kind: str | None = None,
    ) -> List[AgentStreamEvent]:
        return list(self.iter_events(since, limit, turn_id, through, kind))

    def _read_tail_pivot(self, since_sequence: int, tail_events: int) -> Optional[AgentStreamEvent]:
        with self._read_database() as (db, name):
            row = db.execute(
                "SELECT body FROM stream_events WHERE name=? AND sequence>? "
                "ORDER BY sequence DESC LIMIT 1 OFFSET ?",
                (name, since_sequence, max(1, tail_events)),
            ).fetchone()
            if row is None:
                return None
            return AgentStreamEvent.model_validate(unpack(row[0], self._dictionary))

    async def tail_pivot(
        self, since_sequence: int = -1, tail_events: int = 64
    ) -> Optional[AgentStreamEvent]:
        """Return the event immediately preceding the trailing tail_events window."""
        return await _complete_io(self._read_tail_pivot, since_sequence, tail_events)

    async def append(self, event: AgentStreamEvent) -> AgentStreamEvent:
        def write() -> AgentStreamEvent:
            with self._database() as db, db:
                db.execute("BEGIN IMMEDIATE")
                name = self._import(db)
                seq = db.execute(
                    "SELECT coalesce(max(sequence),-1)+1 FROM stream_events WHERE name=?",
                    (name,),
                ).fetchone()[0]
                result = event.model_copy(update={"stream_sequence": seq})
                self._insert(db, name, result)
                return result

        async with self._lock:
            return await _complete_io(write)

    def _ensure_stream(self, db: Any, *, seed_events: List[AgentStreamEvent] | None = None) -> int:
        """Ensure a stream row exists without importing legacy JSONL rows being replaced/cleared."""
        _, logical_name = storage_location(self._path)
        row = db.execute(
            "SELECT id,dictionary FROM streams WHERE name=?", (logical_name,)
        ).fetchone()
        if row:
            self._dictionary = row[1]
            return int(row[0])
        if seed_events:
            raw = b"\n".join(
                _json_bytes(ev.model_dump(mode="json", exclude_defaults=True, exclude_none=True))
                for ev in seed_events[:16]
            )
            self._dictionary = raw[:32768] or self.session_id.encode()
        else:
            self._dictionary = self.session_id.encode()
        return int(
            db.execute(
                "INSERT INTO streams(name,dictionary) VALUES (?,?)",
                (logical_name, self._dictionary),
            ).lastrowid
        )

    def _clear_rows(self) -> None:
        with self._database() as db, db:
            db.execute("BEGIN IMMEDIATE")
            name = self._ensure_stream(db)
            db.execute("UPDATE streams SET generation=generation+1 WHERE id=?", (name,))
            db.execute("DELETE FROM stream_events WHERE name=?", (name,))
            db.execute("DELETE FROM stream_errors WHERE name=?", (name,))
        delete_document(self.cursor_path)
        delete_document(self._path.with_name(self._path.name + ".edit-bak"))
        self._path.unlink(missing_ok=True)

    async def clear(self) -> None:
        async with self._lock, self._read_lock:
            await _complete_io(self._clear_rows)
            self._history.reset()

    def _replace_rows(self, events: List[AgentStreamEvent]) -> None:
        with self._database() as db, db:
            db.execute("BEGIN IMMEDIATE")
            name = self._ensure_stream(db, seed_events=events)
            db.execute("UPDATE streams SET generation=generation+1 WHERE id=?", (name,))
            db.execute("DELETE FROM stream_events WHERE name=?", (name,))
            db.execute("DELETE FROM stream_errors WHERE name=?", (name,))
            for seq, event in enumerate(events):
                self._insert(db, name, event.model_copy(update={"stream_sequence": seq}))

    async def replace_all(self, events: List[AgentStreamEvent]) -> None:
        async with self._lock, self._read_lock:
            await _complete_io(self._replace_rows, events)
            self._history.reset()

    async def read_since(
        self, since_sequence: int = -1, limit: int = 500, *, compact: bool = False
    ) -> AgentStreamEventPage:
        rows = await _complete_io(self._read_rows, since_sequence, max(1, limit) + 1)
        events = rows[: max(1, limit)]
        return AgentStreamEventPage(
            events=compact_history_events(events) if compact else events,
            next_sequence=events[-1].stream_sequence if events else since_sequence,
            has_more=len(rows) > len(events),
        )

    def _read_conversation_page(self, since_sequence: int, limit: int) -> AgentStreamEventPage:
        page = self._history.conversation_page(self._path, since_sequence, limit)
        if not page.events and page.next_sequence == since_sequence and self._path.exists():
            # Ensure a one-time legacy JSONL import has run if the stream row was absent.
            with self._read_database() as (_, name):
                imported = name >= 0
            if imported:
                page = self._history.conversation_page(self._path, since_sequence, limit)
        return page

    def _read_conversation_tail_page(
        self, before_sequence: Optional[int], limit: int
    ) -> AgentStreamEventPage:
        page = self._history.conversation_tail_page(self._path, before_sequence, limit)
        if page.next_sequence < 0 and self._path.exists():
            # An existing stream always reports its tail above, so an empty
            # projection here means the stream row is absent: import the one-time
            # legacy JSONL and read again. Probing before the read would pay an
            # extra connection on every backward page of a stream that kept one.
            with self._read_database() as (_db, name):
                imported = name >= 0
            if imported:
                page = self._history.conversation_tail_page(self._path, before_sequence, limit)
        return page

    @staticmethod
    def _compact_page(page: AgentStreamEventPage) -> AgentStreamEventPage:
        events = []
        for _, run in groupby(
            enumerate(page.events),
            lambda item: item[1].stream_sequence - item[0],
        ):
            events.extend(compact_history_events([event for _, event in run]))
        return page.model_copy(update={"events": events})

    async def read_conversation(
        self, since_sequence: int = -1, limit: int = 500, *, compact: bool = False
    ) -> AgentStreamEventPage:
        async with self._read_lock:
            page = await _complete_io(
                self._read_conversation_page,
                since_sequence,
                max(1, limit),
            )
            return self._compact_page(page) if compact else page

    async def read_conversation_tail(
        self,
        before_sequence: Optional[int] = None,
        limit: int = 500,
        *,
        compact: bool = False,
    ) -> AgentStreamEventPage:
        """Newest conversation page below ``before_sequence`` (``None`` = tail).

        Bounds tail-first hydration to one read: a 250k-event stream answers
        with its newest turns instead of requiring one forward page per chunk
        of transcript before the reader sees anything.
        """
        async with self._read_lock:
            page = await _complete_io(
                self._read_conversation_tail_page,
                before_sequence,
                max(1, limit),
            )
            return self._compact_page(page) if compact else page

    def _read_efficiency_projection(self) -> EfficiencyProjection:
        with self._read_database() as (db, name):
            return read_efficiency_projection_sync(db, name, self._dictionary)

    async def read_efficiency_projection(self) -> EfficiencyProjection:
        """Read a bounded, index-backed projection for efficiency hydration.

        Uses ``stream_kind(name, kind, sequence)`` ``UNION ALL`` queries and
        pure-index tool counts rather than ``read_conversation_tail`` (which
        strips ordinary tool calls) or multi-turn body decompression.
        """
        async with self._read_lock:
            return await _complete_io(self._read_efficiency_projection)

    async def read_turn_since(
        self,
        turn_id: str,
        since_sequence: int,
        through_sequence: int,
        limit: int = 500,
        *,
        compact: bool = False,
    ) -> AgentStreamEventPage:
        rows = await _complete_io(
            self._read_rows,
            since_sequence,
            max(1, limit) + 1,
            turn_id,
            through_sequence,
        )
        events = rows[: max(1, limit)]
        return AgentStreamEventPage(
            events=compact_history_events(events) if compact else events,
            next_sequence=events[-1].stream_sequence if events else since_sequence,
            has_more=len(rows) > len(events),
        )

    def has_events(self) -> bool:
        with self._read_database() as (db, name):
            return (
                db.execute("SELECT 1 FROM stream_events WHERE name=? LIMIT 1", (name,)).fetchone()
                is not None
                or db.execute(
                    "SELECT 1 FROM stream_errors WHERE name=? LIMIT 1", (name,)
                ).fetchone()
                is not None
            )

    async def count(self) -> int:
        def count_rows() -> int:
            with self._read_database() as (db, name):
                return int(
                    db.execute(
                        "SELECT count(*) FROM stream_events WHERE name=?", (name,)
                    ).fetchone()[0]
                )

        return await _complete_io(count_rows)

    async def count_turns(self, *, strict: bool = False) -> int:
        """Count durable starts; strict mode rejects malformed imported history."""

        def count_rows() -> int:
            with self._read_database() as (db, name):
                if (
                    strict
                    and db.execute(
                        "SELECT 1 FROM stream_errors WHERE name=? LIMIT 1", (name,)
                    ).fetchone()
                ):
                    raise RuntimeError("cannot count turns in corrupt agent stream")
                return int(
                    db.execute(
                        "SELECT count(*) FROM stream_events WHERE name=? AND kind=?",
                        (name, AgentStreamEventType.TURN_STARTED.value),
                    ).fetchone()[0]
                )

        return await _complete_io(count_rows)

    def _scan_turn_lifecycle(self, turn_id: str, strict: bool) -> TurnLifecycleSnapshot:
        try:
            with self._read_database() as (db, name):
                if (
                    strict
                    and db.execute(
                        "SELECT 1 FROM stream_errors WHERE name=? LIMIT 1", (name,)
                    ).fetchone()
                ):
                    raise RuntimeError(f"cannot inspect corrupt agent stream {self._path}")
                rows = list(
                    db.execute(
                        "SELECT body FROM stream_events WHERE name=? AND kind IN ('turn_started','turn_completed','error') ORDER BY sequence",
                        (name,),
                    )
                )
        except RuntimeError:
            raise
        except OSError as exc:
            if strict:
                raise RuntimeError(f"cannot inspect agent stream {self._path}") from exc
            return TurnLifecycleSnapshot(
                state=TurnLifecycleState.NOT_STARTED, latest_unfinished=None
            )
        state = TurnLifecycleState.NOT_STARTED
        candidate = None
        for (body,) in rows:
            try:
                event = AgentStreamEvent.model_validate(unpack(body, self._dictionary))
            except (ValueError, KeyError, OSError) as exc:
                if strict:
                    raise RuntimeError(f"cannot inspect corrupt agent stream {self._path}") from exc
                continue
            if event.type == AgentStreamEventType.TURN_STARTED:
                candidate = event
                if event.turn_id == turn_id and state != TurnLifecycleState.TERMINAL:
                    state = TurnLifecycleState.UNFINISHED
            else:
                if event.turn_id == turn_id and state == TurnLifecycleState.UNFINISHED:
                    state = TurnLifecycleState.TERMINAL
                if candidate is not None and (
                    event.turn_id == candidate.turn_id
                    if candidate.turn_id is not None
                    else event.run_epoch == candidate.run_epoch
                ):
                    candidate = None
        return TurnLifecycleSnapshot(state=state, latest_unfinished=candidate)

    async def inspect_turn_lifecycle(self, turn_id: str) -> TurnLifecycleSnapshot:
        if not turn_id:
            raise ValueError("turn_id must not be empty")
        return await _complete_io(self._scan_turn_lifecycle, turn_id, True)

    async def latest_unfinished_turn(self) -> Optional[AgentStreamEvent]:
        snapshot = await _complete_io(self._scan_turn_lifecycle, "__latest__", False)
        return snapshot.latest_unfinished

    async def last_event_at(self) -> Optional[str]:
        return await self._last_time(None)

    async def latest_turn_completed_at(self) -> Optional[str]:
        return await self._last_time("turn_completed")

    def _read_last_event(self, kind: str) -> Optional[AgentStreamEvent]:
        with self._read_database() as (db, name):
            row = db.execute(
                "SELECT body FROM stream_events WHERE name=? AND kind=? "
                "ORDER BY sequence DESC LIMIT 1",
                (name, kind),
            ).fetchone()
            if row is None:
                return None
            return AgentStreamEvent.model_validate(unpack(row[0], self._dictionary))

    async def last_turn_completed(self) -> Optional[AgentStreamEvent]:
        """Newest completed turn, for idle and newer-turn reconciliation."""
        return await _complete_io(self._read_last_event, "turn_completed")

    async def _last_time(self, kind: str | None) -> Optional[str]:
        def last() -> Optional[str]:
            with self._read_database() as (db, name):
                query = "SELECT body FROM stream_events WHERE name=?"
                args: List[Any] = [name]
                if kind:
                    query += " AND kind=?"
                    args.append(kind)
                row = db.execute(query + " ORDER BY sequence DESC LIMIT 1", args).fetchone()
                return str(unpack(row[0], self._dictionary)["created_at"]) if row else None

        return await _complete_io(last)

    async def stream_summary(
        self,
        max_chars: int = _REPLY_EXCERPT_MAX_CHARS,
        max_scan_bytes: int = _REPLY_EXCERPT_SCAN_BYTES,
    ) -> Optional[StreamSummary]:
        """Bounded cached summary of newest reply, activity timestamp, and delivery MRs."""
        return await asyncio.to_thread(
            read_stream_summary_sync, self._path, max_chars, max_scan_bytes
        )

    async def reply_excerpt(
        self,
        max_chars: int = _REPLY_EXCERPT_MAX_CHARS,
        max_scan_bytes: int = _REPLY_EXCERPT_SCAN_BYTES,
    ) -> Optional[ReplyExcerpt]:
        """Newest assistant text for this session, backed by SQLite or legacy JSONL."""
        summary = await self.stream_summary(max_chars=max_chars, max_scan_bytes=max_scan_bytes)
        return summary.excerpt if summary is not None else None

    async def truncate_before(self, sequence: int) -> int:
        def truncate() -> int:
            with self._database() as db, db:
                db.execute("BEGIN IMMEDIATE")
                name = self._import(db)
                db.execute("UPDATE streams SET generation=generation+1 WHERE id=?", (name,))
                return int(
                    db.execute(
                        "DELETE FROM stream_events WHERE name=? AND sequence>=?",
                        (name, sequence),
                    ).rowcount
                )

        async with self._lock, self._read_lock:
            result = await _complete_io(truncate)
            self._history.reset()
            return result

    async def snapshot(self) -> Optional[Path]:
        async with self._lock:
            events = await _complete_io(self._read_rows)
            if not events:
                return None
            backup = self._path.with_name(self._path.name + ".edit-bak")
            await _complete_io(
                write_document,
                backup,
                [event.model_dump(mode="json") for event in events],
            )
            return backup

    async def discard_snapshot(self, backup: Optional[Path]) -> None:
        """Delete this Hub store's SQLite snapshot, never a provider file."""
        if backup is not None:
            await _complete_io(delete_document, backup)

    async def restore(self, backup: Optional[Path]) -> None:
        if backup is None or not document_exists(backup):
            return
        events = await _complete_io(read_document, backup)

        # Preserve cursors, including gaps, across rollback.
        def restore_rows() -> None:
            with self._database() as db, db:
                db.execute("BEGIN IMMEDIATE")
                name = self._ensure_stream(db)
                db.execute("UPDATE streams SET generation=generation+1 WHERE id=?", (name,))
                db.execute("DELETE FROM stream_events WHERE name=?", (name,))
                for event in events:
                    self._insert(db, name, AgentStreamEvent.model_validate(event))

        async with self._lock, self._read_lock:
            await _complete_io(restore_rows)
            self._history.reset()

    async def find_turn_start(self, turn_id: str) -> AgentStreamEvent | None:
        """Read one start event without materializing this Chat's turn history."""
        rows = await _complete_io(self._read_rows, -1, 1, turn_id, None, "turn_started")
        return rows[0] if rows else None

    async def find_turn(self, turn_id: str) -> Optional[Tuple[int, int, str, List[Dict[str, Any]]]]:
        """Locate a turn while preserving the established four-field contract."""

        result = await self.find_turn_with_metadata(turn_id)
        if result is None:
            return None
        sequence, turn_index, text, attachments, _metadata = result
        return sequence, turn_index, text, attachments

    async def find_turn_with_metadata(
        self, turn_id: str
    ) -> Optional[Tuple[int, int, str, List[Dict[str, Any]], Dict[str, Any]]]:
        """Locate a turn by its ``turn_id``.

        Returns ``(stream_sequence, turn_index, turn_text, attachments,
        metadata)``. ``find_turn`` retains the historical four-field result.

        - ``stream_sequence`` is the ``stream_sequence`` of the matching
          ``turn_started`` event (the truncation point for the Hub store).
        - ``turn_index`` is the 0-based count of ``turn_started`` events up to
          and including the matching one.
        - ``turn_text`` is the ``payload.summary`` of the ``turn_started``
          event (the user's message text, possibly redacted).  It is used to
          match the Hub turn to its provider user message by content rather
          than by ordinal count, so a failed delivery cannot shift the
          mapping onto the wrong provider message.
        - ``attachments`` is the ``payload.attachments`` list of the
          ``turn_started`` event (opaque attachment metadata: id, mime_type,
          bytes, width, height).  Edit-resend uses it to re-reference the
          original turn's image attachments in the new turn so they are not
          silently dropped.
        - ``metadata`` is the server-authored turn metadata used to reconstruct
          provider-visible text without consulting mutable binding state.

        Returns ``None`` if no ``turn_started`` event carries ``turn_id``.
        """
        events = await _complete_io(self._read_rows, -1, None, None, None, "turn_started")
        for index, event in enumerate(events):
            if event.turn_id != turn_id:
                continue
            payload = event.payload
            summary = payload.get("summary")
            attachments = payload.get("attachments")
            metadata = payload.get("metadata")
            return (
                event.stream_sequence,
                index,
                summary if isinstance(summary, str) else "",
                (
                    [item for item in attachments if isinstance(item, dict)]
                    if isinstance(attachments, list)
                    else []
                ),
                dict(metadata) if isinstance(metadata, dict) else {},
            )
        return None
