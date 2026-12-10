#!/usr/bin/env python3
"""Measure Chat conversation-open cost against a real ``storage.sqlite3``.

Read-only by construction: the database is opened with ``mode=ro`` and the
projection's own connection factory is redirected to that read-only handle, so
this harness can profile the live Hub state without ever writing to it.

The two numbers it reports are the two client strategies:

``cold open``
    The forward catch-up loop a cold Chat open used to run: page after page from
    sequence -1 until the transcript is exhausted or the converter reaches the
    live tail. Each page is one HTTP round trip.
``tail open``
    One backward page: the newest turns, aligned to a whole-turn boundary.

Run it against a copy or the live database:

    python backend/scripts/profile_conversation_load.py \
        --db /home/tiger/.claude_hub/storage.sqlite3 --streams 3
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from claude_hub.services.agent_stream import history as history_module  # noqa: E402
from claude_hub.services.agent_stream.history import ConversationHistoryIndex  # noqa: E402
from claude_hub.services.agent_stream.store import AgentStreamStore  # noqa: E402

DATABASE: Path = Path(".")
# The forward page size the Chat client used for cold hydration.
FORWARD_PAGE = 5_000
# The bounded tail page the Chat client now opens with.
TAIL_PAGE = 800
# A cold open that needs more round trips than this is already unusable.
MAX_FORWARD_PAGES = 40


_OPEN_CONNECTIONS: List[Any] = []


def read_only_connection(_path: Path) -> Any:
    # Every logical stream name resolves to the same physical database; opening
    # read-only is what keeps this harness safe against live state. sqlite3's own
    # ``with`` support manages a transaction, not the handle, so the harness owns
    # closing these: a 35-page walk would otherwise leak one descriptor per page.
    connection_handle = sqlite3.connect(f"file:{DATABASE}?mode=ro", uri=True)
    _OPEN_CONNECTIONS.append(connection_handle)
    return connection_handle


def close_open_connections() -> None:
    while _OPEN_CONNECTIONS:
        _OPEN_CONNECTIONS.pop().close()


def page_bytes(page: Any) -> int:
    return sum(len(json.dumps(event.model_dump(mode="json"))) for event in page.events)


def streams_by_size(db: sqlite3.Connection, limit: int) -> List[Tuple[int, str, int, int]]:
    rows = db.execute(
        "SELECT name, count(*), sum(length(body)) FROM stream_events "
        "GROUP BY name ORDER BY sum(visible) DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [(int(name), "", int(count), int(size or 0)) for name, count, size in rows]


def logical_names(db: sqlite3.Connection, ids: List[int]) -> dict[int, str]:
    placeholders = ",".join("?" for _ in ids)
    return {
        int(stream_id): str(name)
        for stream_id, name in db.execute(
            f"SELECT id,name FROM streams WHERE id IN ({placeholders})", ids
        )
    }


def measure_forward(index: ConversationHistoryIndex, path: Path, total: int) -> dict[str, Any]:
    started = time.perf_counter()
    since = -1
    pages = 0
    events = 0
    payload = 0
    while pages < MAX_FORWARD_PAGES:
        page = index.conversation_page(path, since, FORWARD_PAGE)
        pages += 1
        events += len(page.events)
        payload += page_bytes(page)
        since = page.next_sequence
        if not page.has_more:
            break
    return {
        "seconds": time.perf_counter() - started,
        "pages": pages,
        "events": events,
        "bytes": payload,
        "complete": not page.has_more,
    }


def measure_tail(index: ConversationHistoryIndex, path: Path) -> dict[str, Any]:
    started = time.perf_counter()
    page = index.conversation_tail_page(path, None, TAIL_PAGE)
    elapsed = time.perf_counter() - started
    return {
        "seconds": elapsed,
        "events": len(page.events),
        "bytes": page_bytes(page),
        "has_older": page.has_older,
        "next_sequence": page.next_sequence,
        "previous_sequence": page.previous_sequence,
    }


def measure_older(index: ConversationHistoryIndex, path: Path, before: int) -> dict[str, Any]:
    started = time.perf_counter()
    page = index.conversation_tail_page(path, before, TAIL_PAGE)
    elapsed = time.perf_counter() - started
    return {
        "seconds": elapsed,
        "events": len(page.events),
        "bytes": page_bytes(page),
        "has_older": page.has_older,
    }


def export_pages(index: ConversationHistoryIndex, path: Path, directory: Path) -> dict[str, Any]:
    """Write the exact JSON pages both Chat hydration strategies request.

    The Chat client hydrates with ``compact=true``: the legacy cold open walked
    forward with 5k-event pages until the transcript ended, the tail-first open
    asks for one 800-event backward page and pages older on demand. Exporting
    the real payloads lets the frontend benchmark measure parse and render cost
    on the same bytes the server would send, without committing transcript
    data to the repository.
    """
    directory.mkdir(parents=True, exist_ok=True)
    forward_pages: List[dict[str, Any]] = []
    older_pages: List[dict[str, Any]] = []
    written: dict[str, Any] = {"tail_page": None}
    since = -1
    pages = 0
    while pages < MAX_FORWARD_PAGES:
        started = time.perf_counter()
        page = index.conversation_page(path, since, FORWARD_PAGE)
        compacted = AgentStreamStore._compact_page(page)
        target = directory / f"forward-{pages:03d}.json"
        target.write_text(compacted.model_dump_json(), encoding="utf-8")
        forward_pages.append(
            {
                "file": target.name,
                "bytes": target.stat().st_size,
                "events": len(compacted.events),
                "server_ms": (time.perf_counter() - started) * 1000,
            }
        )
        pages += 1
        since = page.next_sequence
        if not page.has_more:
            break
    started = time.perf_counter()
    tail = AgentStreamStore._compact_page(index.conversation_tail_page(path, None, TAIL_PAGE))
    tail_path = directory / "tail-000.json"
    tail_path.write_text(tail.model_dump_json(), encoding="utf-8")
    written["tail_page"] = {
        "file": tail_path.name,
        "bytes": tail_path.stat().st_size,
        "events": len(tail.events),
        "server_ms": (time.perf_counter() - started) * 1000,
    }
    before = tail.previous_sequence
    for ordinal in range(1, 3):
        if before < 0:
            break
        started = time.perf_counter()
        older = AgentStreamStore._compact_page(
            index.conversation_tail_page(path, before, TAIL_PAGE)
        )
        older_path = directory / f"tail-{ordinal:03d}.json"
        older_path.write_text(older.model_dump_json(), encoding="utf-8")
        older_pages.append(
            {
                "file": older_path.name,
                "bytes": older_path.stat().st_size,
                "events": len(older.events),
                "server_ms": (time.perf_counter() - started) * 1000,
            }
        )
        if not older.has_older:
            break
        before = older.previous_sequence
    written["forward_pages"] = forward_pages
    written["older_pages"] = older_pages
    (directory / "manifest.json").write_text(json.dumps(written, indent=2), encoding="utf-8")
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--streams", type=int, default=3)
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--export",
        type=Path,
        help="write real hydration pages per stream under this directory",
    )
    args = parser.parse_args()

    global DATABASE
    DATABASE = args.db
    logical_root = Path("/runtime-root")
    db = read_only_connection(args.db)
    selected = streams_by_size(db, args.streams)
    names = logical_names(db, [stream_id for stream_id, *_ in selected])
    setattr(history_module, "connection", read_only_connection)
    index = ConversationHistoryIndex()
    results: List[dict[str, Any]] = []
    for stream_id, _unused, count, size in selected:
        logical = names[stream_id]

        def logical_location(path: Path, _logical: str = logical) -> tuple[Path, str]:
            # ``storage_location`` maps an absolute state path back to the
            # logical stream name in ``streams.name``; feeding it that path
            # keeps the real lookup path in play.
            return logical_root, _logical

        path = logical_root / logical
        setattr(history_module, "storage_location", logical_location)
        if args.export is not None:
            exported = export_pages(index, path, args.export / logical.replace("/", "_"))
        else:
            exported = None
        cold = measure_forward(index, path, count)
        tail = measure_tail(index, path)
        older = (
            measure_older(index, path, int(tail["previous_sequence"]))
            if tail["previous_sequence"] >= 0
            else None
        )
        results.append(
            {
                "stream": logical,
                "stream_events": count,
                "compressed_bytes": size,
                "cold_open": cold,
                "tail_open": tail,
                "older_page": older,
                "exported": exported,
            }
        )
    close_open_connections()
    if args.json:
        print(json.dumps(results, indent=2))
        return 0
    for result in results:
        report_cold: dict[str, Any] = result["cold_open"]
        report_tail: dict[str, Any] = result["tail_open"]
        report_older: Optional[dict[str, Any]] = result["older_page"]
        speedup = report_cold["seconds"] / report_tail["seconds"] if report_tail["seconds"] else 0.0
        print(f"\n{result['stream']}")
        print(f"  durable rows   : {result['stream_events']:,}")
        print(
            f"  cold open      : {report_cold['seconds'] * 1000:8.0f} ms  "
            f"{report_cold['pages']:3d} round trips  {report_cold['events']:6d} events  "
            f"{report_cold['bytes'] / 1e6:6.2f} MB  complete={report_cold['complete']}"
        )
        print(
            f"  tail open      : {report_tail['seconds'] * 1000:8.0f} ms  "
            f"  1 round trip   {report_tail['events']:6d} events  "
            f"{report_tail['bytes'] / 1e6:6.2f} MB  has_older={report_tail['has_older']}"
        )
        if report_older is not None:
            print(
                f"  older page     : {report_older['seconds'] * 1000:8.0f} ms  "
                f"  1 round trip   {report_older['events']:6d} events  "
                f"{report_older['bytes'] / 1e6:6.2f} MB  has_older={report_older['has_older']}"
            )
        print(f"  tail vs cold   : {speedup:6.1f}x faster")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
