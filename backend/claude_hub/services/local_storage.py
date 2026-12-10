"""One SQLite WAL engine for Hub-owned durable documents and stream events.

Logical legacy paths identify records; JSON is read only for first import. Sources
are retained as recovery evidence, never rewritten. A committed document marker
prevents stale sources from being imported again, including after deletion.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import zlib
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pydantic_core

from .runtime_isolation import resolve_runtime_home, resolve_state_root

_SCHEMA_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_PREPARED_WRITE = threading.local()
_INITIALIZED_DATABASES: set[tuple[str, int, int]] = set()
# Content-addressed caches keyed by cryptographic SHA-256 digests. Because a
# SHA-256 digest uniquely identifies immutable UTF-8 JSON text, entries never
# go stale across transactions, rollbacks, threads, or external writers.
_RAW_BY_DIGEST: OrderedDict[bytes, str] = OrderedDict()
_DOC_JSON_CACHE: OrderedDict[bytes, str] = OrderedDict()
_MAX_RAW_CACHE_ENTRIES = 32768
_MAX_DOC_CACHE_ENTRIES = 32


def _json_bytes(value: Any) -> bytes:
    try:
        return pydantic_core.to_json(value)
    except (TypeError, ValueError):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def _cache_raw(digest: bytes, raw_str: str) -> None:
    with _CACHE_LOCK:
        _RAW_BY_DIGEST[digest] = raw_str
        if len(_RAW_BY_DIGEST) > _MAX_RAW_CACHE_ENTRIES:
            _RAW_BY_DIGEST.popitem(last=False)


def _get_cached_raw(digest: bytes) -> str | None:
    with _CACHE_LOCK:
        value = _RAW_BY_DIGEST.get(digest)
        if value is not None:
            _RAW_BY_DIGEST.move_to_end(digest)
        return value


def _cache_doc(doc_digest: bytes, doc_str: str) -> None:
    with _CACHE_LOCK:
        _DOC_JSON_CACHE[doc_digest] = doc_str
        _DOC_JSON_CACHE.move_to_end(doc_digest)
        if len(_DOC_JSON_CACHE) > _MAX_DOC_CACHE_ENTRIES:
            _DOC_JSON_CACHE.popitem(last=False)


def _get_cached_doc(doc_digest: bytes) -> str | None:
    with _CACHE_LOCK:
        value = _DOC_JSON_CACHE.get(doc_digest)
        if value is not None:
            _DOC_JSON_CACHE.move_to_end(doc_digest)
        return value


def _compute_doc_digest(layout_blob: bytes, key_digests: list[tuple[str, bytes]]) -> bytes:
    h = hashlib.sha256(layout_blob)
    for key, digest in key_digests:
        h.update(key.encode("utf-8"))
        h.update(digest)
    return h.digest()


def storage_location(path: Path) -> tuple[Path, str]:
    path = path.absolute()
    home = resolve_runtime_home().absolute()
    state = resolve_state_root().absolute()
    # Canonicalize directory aliases without following a symlink at the final
    # document name: lifecycle ownership belongs to that logical file name.
    canonical_path = path.parent.resolve() / path.name
    canonical_home = home.resolve()
    canonical_state = state.resolve()
    if canonical_path.is_relative_to(canonical_home):
        return home / "storage.sqlite3", str(canonical_path.relative_to(canonical_home))
    if canonical_path.is_relative_to(canonical_state):
        # Changing an external workspace-root override selects different state,
        # even when top-level metadata keeps the same runtime home/database.
        identity = hashlib.sha256(str(canonical_state).encode()).hexdigest()
        name = (
            "workspace-roots/" + identity + "/" + str(canonical_path.relative_to(canonical_state))
        )
        return home / "storage.sqlite3", name
    root = path.parent
    for parent in path.parents:
        if parent.name == "workspaces":
            root = parent.parent
            break
    else:
        for parent in path.parents:
            if parent.name == "agent_streams":
                root = parent.parent.parent
                break
        else:
            if path.name in ("state.json", "state.json.bak", ".namespace"):
                root = path.parent.parent
            elif root.name == "secrets":
                root = root.parent
    # Apply the existing linked-worktree live-home guard to explicit legacy
    # paths too; a forgotten caller override must not bootstrap production.
    resolve_runtime_home(environ={**os.environ, "CLAUDE_HUB_HOME": str(root)})
    return root / "storage.sqlite3", str(path.relative_to(root))


@contextmanager
def connection(path: Path) -> Iterator[sqlite3.Connection]:
    database, _ = storage_location(path)
    db_identity: tuple[str, int, int] | None = None
    try:
        stat_res = database.stat()
        candidate_id = (str(database), stat_res.st_dev, stat_res.st_ino)
        if candidate_id in _INITIALIZED_DATABASES and (stat_res.st_mode & 0o777) == 0o600:
            db_identity = candidate_id
    except OSError:
        db_identity = None

    if db_identity is None:
        database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        db = sqlite3.connect(database, timeout=30)
    except sqlite3.Error as exc:
        raise OSError(f"Cannot open SQLite storage: {database}: {exc}") from exc
    try:
        if db_identity is not None:
            db.execute("PRAGMA synchronous=FULL")
        else:
            with _SCHEMA_LOCK:
                database.chmod(0o600)
                deadline = time.monotonic() + 30
                while True:
                    try:
                        if db.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                            break
                        db.execute("PRAGMA journal_mode=WAL")
                        break
                    except sqlite3.OperationalError as exc:
                        if "locked" not in str(exc) or time.monotonic() >= deadline:
                            raise
                        time.sleep(0.01)
                db.execute("PRAGMA synchronous=FULL")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version not in (0, 1):
                    raise OSError(f"Unsupported SQLite storage version: {version}")
                if version == 0:
                    db.executescript("""
                        CREATE TABLE IF NOT EXISTS documents (
                            name TEXT PRIMARY KEY, layout BLOB NOT NULL
                        );
                        CREATE TABLE IF NOT EXISTS document_rows (
                            name TEXT NOT NULL, key TEXT NOT NULL, digest BLOB NOT NULL, body BLOB NOT NULL,
                            PRIMARY KEY(name,key)
                        ) WITHOUT ROWID;
                        CREATE TABLE IF NOT EXISTS streams (
                            id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, generation INTEGER NOT NULL DEFAULT 0, dictionary BLOB NOT NULL
                        );
                        CREATE TABLE IF NOT EXISTS stream_events (
                            name INTEGER NOT NULL, sequence INTEGER NOT NULL, turn_id TEXT,
                            kind TEXT NOT NULL, visible INTEGER NOT NULL, identity TEXT, body BLOB NOT NULL,
                            PRIMARY KEY(name,sequence)
                        );
                        CREATE TABLE IF NOT EXISTS stream_errors (
                            name INTEGER NOT NULL, line INTEGER NOT NULL, raw BLOB NOT NULL,
                            PRIMARY KEY(name,line)
                        ) WITHOUT ROWID;
                        CREATE INDEX IF NOT EXISTS stream_turn ON stream_events(name,turn_id,sequence);
                        CREATE INDEX IF NOT EXISTS stream_kind ON stream_events(name,kind,sequence);
                        CREATE INDEX IF NOT EXISTS stream_identity ON stream_events(name,identity) WHERE turn_id IS NOT NULL AND identity IS NOT NULL;
                    """)
                    db.execute("PRAGMA user_version=1")
                try:
                    init_stat = database.stat()
                    _INITIALIZED_DATABASES.add((str(database), init_stat.st_dev, init_stat.st_ino))
                except OSError:
                    pass
        yield db
    except (sqlite3.Error, zlib.error) as exc:
        raise OSError(f"SQLite storage failed: {database}: {exc}") from exc
    finally:
        db.close()


def pack(value: Any, dictionary: bytes = b"") -> bytes:
    raw = _json_bytes(value)
    if not dictionary:
        return zlib.compress(raw, 6)
    compressor = zlib.compressobj(6, zdict=dictionary)
    return compressor.compress(raw) + compressor.flush()


def unpack(value: bytes, dictionary: bytes = b"") -> Any:
    try:
        if not dictionary:
            return json.loads(zlib.decompress(value).decode("utf-8"))
        decompressor = zlib.decompressobj(zdict=dictionary)
        return json.loads((decompressor.decompress(value) + decompressor.flush()).decode("utf-8"))
    except zlib.error as exc:
        raise OSError(f"Corrupt compressed SQLite payload: {exc}") from exc


def _field_entry(field: str, value: Any, rows: dict[str, bytes]) -> Any:
    """Build one layout entry and record its row bytes in ``rows``."""
    if not isinstance(value, (list, dict)):
        return ["value", value]
    keys = []
    items = enumerate(value) if isinstance(value, list) else value.items()
    for index, item in items:
        # Lists with stable ids avoid rewriting subsequent rows on delete.
        identity = str(item["id"]) if isinstance(item, dict) and "id" in item else str(index)
        key = _json_bytes([field, identity]).decode("utf-8")
        if key in rows:
            key = _json_bytes([field, str(index), identity]).decode("utf-8")
        rows[key] = _json_bytes(item)
        keys.append([index, key])
    return ["list" if isinstance(value, list) else "dict", keys]


def _parts(payload: Any) -> tuple[bytes, dict[str, bytes]]:
    """Partition collection entries so unchanged records never enter the WAL."""
    rows: dict[str, bytes] = {}
    root_list = isinstance(payload, list)
    if root_list:
        payload = {"": payload}
    if not isinstance(payload, dict):
        return pack(["value", payload]), rows
    layout = {field: _field_entry(field, value, rows) for field, value in payload.items()}
    return pack(["root-list" if root_list else "object", layout]), rows


def _parts_and_digests(
    payload: Any,
) -> tuple[bytes, dict[str, bytes], dict[str, bytes]]:
    layout, rows = _parts(payload)
    digests = {key: hashlib.sha256(value).digest() for key, value in rows.items()}
    return layout, rows, digests


def _write(db: sqlite3.Connection, name: str, payload: Any) -> None:
    prepared = getattr(_PREPARED_WRITE, "pair", None)
    if prepared is not None and prepared[0] == id(payload):
        layout, rows, digests = prepared[1]
    else:
        layout, rows, digests = _parts_and_digests(payload)
    old = dict(db.execute("SELECT key,digest FROM document_rows WHERE name=?", (name,)))
    db.executemany(
        "DELETE FROM document_rows WHERE name=? AND key=?",
        [(name, k) for k in old.keys() - rows.keys()],
    )
    changed = []
    for key, value in rows.items():
        digest = digests[key]
        if old.get(key) != digest:
            changed.append((name, key, digest, zlib.compress(value, 6)))
            _cache_raw(digest, value.decode("utf-8"))
    db.executemany(
        "INSERT INTO document_rows VALUES (?,?,?,?) ON CONFLICT(name,key) DO UPDATE SET digest=excluded.digest, body=excluded.body",
        changed,
    )
    db.execute(
        "INSERT INTO documents VALUES (?,?) ON CONFLICT(name) DO UPDATE SET layout=excluded.layout WHERE layout<>excluded.layout",
        (name, layout),
    )


def document_exists(path: Path) -> bool:
    database, name = storage_location(path)
    if not database.exists():
        return path.exists()
    with connection(path) as db:
        row = db.execute("SELECT layout FROM documents WHERE name=?", (name,)).fetchone()
        return unpack(row[0])[0] != "deleted" if row else path.exists()


def read_document(path: Path) -> Any:
    _, name = storage_location(path)
    with connection(path) as db:
        with db:
            db.execute("BEGIN")
            record = db.execute("SELECT layout FROM documents WHERE name=?", (name,)).fetchone()
            if record is None:
                db.rollback()
                db.execute("BEGIN IMMEDIATE")
                record = db.execute("SELECT layout FROM documents WHERE name=?", (name,)).fetchone()
            if record is None:
                payload = json.loads(path.read_text(encoding="utf-8"))
                _write(db, name, payload)
                return payload
            key_digests = db.execute(
                "SELECT key,digest FROM document_rows WHERE name=?", (name,)
            ).fetchall()
            if key_digests:
                doc_digest = _compute_doc_digest(record[0], key_digests)
                cached_doc = _get_cached_doc(doc_digest)
                if cached_doc is not None:
                    return json.loads(cached_doc)
            else:
                doc_digest = None
            kind, layout = unpack(record[0])
            if kind == "deleted":
                raise FileNotFoundError(path)
            if kind == "value":
                return layout
            cached_raw_by_key: dict[str, str] = {}
            missing_body = False
            for key, digest in key_digests:
                cached_raw = _get_cached_raw(digest)
                if cached_raw is None:
                    missing_body = True
                    break
                cached_raw_by_key[key] = cached_raw
            rows: dict[str, Any] = {}
            if missing_body:
                for key, digest, body in db.execute(
                    "SELECT key,digest,body FROM document_rows WHERE name=?", (name,)
                ):
                    raw_str = cached_raw_by_key.get(key) or _get_cached_raw(digest)
                    if raw_str is None:
                        try:
                            raw_str = zlib.decompress(body).decode("utf-8")
                        except zlib.error as exc:
                            raise OSError(f"Corrupt SQLite row in {path}: {exc}") from exc
                        _cache_raw(digest, raw_str)
                    rows[key] = json.loads(raw_str)
            else:
                for key, raw_str in cached_raw_by_key.items():
                    rows[key] = json.loads(raw_str)
            result: dict[str, Any] = {}
            for field, (shape, value) in layout.items():
                if shape == "value":
                    result[field] = value
                elif shape == "list":
                    result[field] = [rows[key] for _, key in value]
                else:
                    result[field] = {index: rows[key] for index, key in value}
            out = result[""] if kind == "root-list" else result
            if doc_digest is not None:
                _cache_doc(doc_digest, _json_bytes(out).decode("utf-8"))
            return out


def write_document(path: Path, payload: Any) -> None:
    _, name = storage_location(path)
    _PREPARED_WRITE.pair = (id(payload), _parts_and_digests(payload))
    try:
        with connection(path) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _write(db, name, payload)
    finally:
        _PREPARED_WRITE.pair = None


class DocumentNotSliceable(Exception):
    """The stored shape cannot accept a row-level merge; the caller must full-write."""


def _layout_row_keys(entry: Any) -> list[str]:
    """Row keys referenced by one stored layout entry."""
    if not isinstance(entry, list) or len(entry) != 2 or entry[0] == "value":
        return []
    pairs = entry[1]
    if not isinstance(pairs, list):
        return []
    return [
        pair[1]
        for pair in pairs
        if isinstance(pair, list) and len(pair) == 2 and isinstance(pair[1], str)
    ]


def _existing_digests(db: sqlite3.Connection, name: str, keys: list[str]) -> dict[str, bytes]:
    """Digests of the named rows only: a slice never scans the whole document."""
    found: dict[str, bytes] = {}
    for start in range(0, len(keys), 400):
        chunk = keys[start : start + 400]
        placeholders = ",".join("?" * len(chunk))
        found.update(
            db.execute(
                f"SELECT key,digest FROM document_rows WHERE name=? AND key IN ({placeholders})",
                (name, *chunk),
            )
        )
    return found


def write_document_slice(
    path: Path,
    *,
    replace: Mapping[str, Any] | None = None,
    items: Mapping[str, Mapping[str, Any]] | None = None,
    append: Mapping[str, Sequence[Any]] | None = None,
    expected_lengths: Mapping[str, int] | None = None,
) -> None:
    """Merge selected records into a stored object document.

    Whole-document writes re-serialize every row and diff the whole table. A
    caller that already knows which records changed uses this entry point
    instead, so one record update costs one row instead of the full document:

    - ``replace`` rewrites a top-level field completely (scalars and small
      collections); the field's stale rows are dropped.
    - ``items`` updates existing list/dict entries in place, addressed by the
      same identity a full write would use (``id`` when present, else index).
    - ``append`` adds entries at the end of an existing list field.
    - ``expected_lengths`` pins the stored length an ``append`` extends, so a
      reader that probed the length earlier cannot append onto a moved tail.

    Untouched rows are never serialized, and a row whose bytes match its stored
    digest is not written again. An identity that repeats inside one field
    resolves to its first stored occurrence, which is the only entry a full
    write would have keyed by the bare identity. The commit is one ``BEGIN IMMEDIATE``
    transaction, so a failed slice leaves the previous document intact and
    callers keep their existing fail-closed rollback. ``DocumentNotSliceable``
    means the stored shape cannot absorb the merge (missing document, scalar
    root, or an identity that a full write would have keyed differently); the
    caller must fall back to :func:`write_document`.
    """
    # ``items`` addresses rows that already exist and ``append`` adds new ones,
    # so one field may be named by both; only a ``replace`` would collide, since
    # it re-derives the whole field and drops the rows the other two write.
    if set(replace or {}) & (set(items or {}) | set(append or {})):
        raise DocumentNotSliceable(f"a replaced field is also merged: {path}")
    _, name = storage_location(path)
    with connection(path) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            record = db.execute("SELECT layout FROM documents WHERE name=?", (name,)).fetchone()
            if record is None:
                raise DocumentNotSliceable(f"no stored document to merge: {path}")
            kind, layout = unpack(record[0])
            if kind != "object" or not isinstance(layout, dict):
                raise DocumentNotSliceable(f"stored document is not an object: {path}")
            rows: dict[str, bytes] = {}
            dropped: list[str] = []
            merged = dict(layout)
            layout_changed = False
            for field, value in (replace or {}).items():
                field_rows: dict[str, bytes] = {}
                entry = _field_entry(field, value, field_rows)
                dropped.extend(
                    key for key in _layout_row_keys(layout.get(field)) if key not in field_rows
                )
                rows.update(field_rows)
                if layout.get(field) != entry:
                    merged[field] = entry
                    layout_changed = True
            for field, changes in (items or {}).items():
                entry = merged.get(field)
                if (
                    not isinstance(entry, list)
                    or len(entry) != 2
                    or entry[0]
                    not in {
                        "list",
                        "dict",
                    }
                ):
                    raise DocumentNotSliceable(f"field {field!r} is not a collection: {path}")
                pairs = entry[1]
                by_key = {pair[1]: pair for pair in pairs if isinstance(pair, list)}
                for identity, value in changes.items():
                    key = _json_bytes([field, identity]).decode("utf-8")
                    pair = by_key.get(key)
                    if pair is None:
                        # A duplicate identity is stored with its position
                        # appended; resolve it from the stored pairs only.
                        secondary = [
                            candidate
                            for candidate in pairs
                            if isinstance(candidate, list)
                            and candidate[1]
                            == _json_bytes([field, str(candidate[0]), identity]).decode("utf-8")
                        ]
                        if len(secondary) != 1:
                            raise DocumentNotSliceable(
                                f"unknown {field!r} identity {identity!r}: {path}"
                            )
                        pair = secondary[0]
                    rows[pair[1]] = _json_bytes(value)
            for field, values in (append or {}).items():
                entry = merged.get(field)
                if not isinstance(entry, list) or len(entry) != 2 or entry[0] != "list":
                    raise DocumentNotSliceable(f"field {field!r} is not a list: {path}")
                pairs = entry[1]
                expected = (expected_lengths or {}).get(field)
                if expected is not None and len(pairs) != expected:
                    raise DocumentNotSliceable(
                        f"field {field!r} moved from {expected} to {len(pairs)} entries: {path}"
                    )
                existing = {pair[1] for pair in pairs if isinstance(pair, list)}
                for value in values:
                    index = len(pairs)
                    identity = (
                        str(value["id"])
                        if isinstance(value, dict) and "id" in value
                        else str(index)
                    )
                    key = _json_bytes([field, identity]).decode("utf-8")
                    if key in existing:
                        key = _json_bytes([field, str(index), identity]).decode("utf-8")
                    rows[key] = _json_bytes(value)
                    pairs.append([index, key])
                    existing.add(key)
                    layout_changed = True
            digests = {key: hashlib.sha256(value).digest() for key, value in rows.items()}
            stored = _existing_digests(db, name, list(rows))
            changed = [
                (name, key, digest, zlib.compress(rows[key], 6))
                for key, digest in digests.items()
                if stored.get(key) != digest
            ]
            for key, digest in digests.items():
                if stored.get(key) != digest:
                    _cache_raw(digest, rows[key].decode("utf-8"))
            if dropped:
                db.executemany(
                    "DELETE FROM document_rows WHERE name=? AND key=?",
                    [(name, key) for key in dropped],
                )
            db.executemany(
                "INSERT INTO document_rows VALUES (?,?,?,?) ON CONFLICT(name,key) DO UPDATE SET digest=excluded.digest, body=excluded.body",
                changed,
            )
            if layout_changed:
                db.execute(
                    "INSERT INTO documents VALUES (?,?) ON CONFLICT(name) DO UPDATE SET layout=excluded.layout WHERE layout<>excluded.layout",
                    (name, pack(["object", merged])),
                )


def has_stored_document(path: Path) -> bool:
    database, name = storage_location(path)
    if not database.exists():
        return False
    with connection(path) as db:
        return db.execute("SELECT 1 FROM documents WHERE name=?", (name,)).fetchone() is not None


def document_collection_size(path: Path, field: str) -> int | None:
    """Stored entry count of one top-level collection, or ``None`` when absent."""
    _, name = storage_location(path)
    with connection(path) as db:
        record = db.execute("SELECT layout FROM documents WHERE name=?", (name,)).fetchone()
        if record is None:
            return None
        kind, layout = unpack(record[0])
        if kind != "object" or not isinstance(layout, dict):
            return None
        entry = layout.get(field)
        if not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[1], list):
            return None
        return len(entry[1])


def delete_document(path: Path) -> None:
    """Retire a logical document without allowing an old JSON source to revive it."""
    _, name = storage_location(path)
    with connection(path) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM document_rows WHERE name=?", (name,))
        db.execute(
            "INSERT INTO documents VALUES (?,?) ON CONFLICT(name) DO UPDATE SET layout=excluded.layout",
            (name, pack(["deleted", None])),
        )
    path.unlink(missing_ok=True)


def retire_namespace(directory: Path) -> None:
    """Retire DB rows after a workspace owner has fenced all session resources."""
    _, prefix = storage_location(directory / ".namespace")
    prefix = prefix.removesuffix(".namespace")
    with connection(directory / ".namespace") as db, db:
        db.execute("BEGIN IMMEDIATE")
        names = [
            row[0]
            for row in db.execute(
                "SELECT name FROM documents WHERE substr(name,1,?)=?",
                (len(prefix), prefix),
            )
        ]
        for name in names:
            db.execute("DELETE FROM document_rows WHERE name=?", (name,))
            db.execute(
                "UPDATE documents SET layout=? WHERE name=?",
                (pack(["deleted", None]), name),
            )
        streams = [
            row[0]
            for row in db.execute(
                "SELECT id FROM streams WHERE substr(name,1,?)=?", (len(prefix), prefix)
            )
        ]
        for stream in streams:
            db.execute("DELETE FROM stream_events WHERE name=?", (stream,))
            db.execute("DELETE FROM stream_errors WHERE name=?", (stream,))
            db.execute("UPDATE streams SET generation=generation+1 WHERE id=?", (stream,))
