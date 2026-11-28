"""Unified SQLite event stream for Dot and Hub background notifications.

Stores ``hub_events`` and ``hub_event_cursors`` inside the runtime SQLite WAL
database (`storage.sqlite3`) via ``local_storage.connection``, providing:
- Append-only monotonic event sequences (`seq`) with `dedupe_key` idempotency.
- Per-source hourly sliding-window rate limiting (`60/hour`, suppressed receipts
  consume 0 quota).
- Quiet-window deferral (`23:30` to `09:00` local time) for non-urgent events.
- Subscriber cursor management (`ack_seq`) with compatibility adapters for
  `/api/dot/inbox` and `/api/dot/inbox/ack`.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import time
import uuid
from contextlib import AbstractContextManager, closing
from dataclasses import dataclass, field
from datetime import datetime
from datetime import time as dtime
from datetime import timedelta
from pathlib import Path
from typing import Any, Iterable, Literal, Optional

from . import local_storage
from .runtime_isolation import resolve_runtime_home

EVENTS_PER_HOUR = 60
PASSIVE_INBOX_LIMIT = 200
_WINDOW_SECONDS = 3600.0
_QUIET_START = dtime(23, 30)
_QUIET_END = dtime(9, 0)

_URGENT_KINDS = frozenset(
    {
        "task_failed",
        "task_needs_input",
        "task_stalled",
        "disk_alert",
        "system.disk_alert",
    }
)

_HUB_EVENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS hub_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT UNIQUE NOT NULL,
    topic TEXT NOT NULL,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'normal',
    trust_level TEXT NOT NULL DEFAULT 'trusted_internal',
    subscriber TEXT NOT NULL DEFAULT 'dot',
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    workspace_id TEXT NOT NULL DEFAULT '',
    card_id TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    deliver_after REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS hub_events_subscriber_seq
    ON hub_events(subscriber, seq);
CREATE INDEX IF NOT EXISTS hub_events_source_window
    ON hub_events(source, created_at);
CREATE TABLE IF NOT EXISTS hub_event_cursors (
    subscriber TEXT PRIMARY KEY,
    ack_seq INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS _migrations (
    name TEXT PRIMARY KEY
);
"""

_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[str] = set()
logger = logging.getLogger(__name__)


def _legacy_dot_dir(anchor_path: Optional[Path] = None) -> Path:
    if anchor_path is not None:
        resolved = Path(anchor_path).expanduser().resolve()
        if (
            resolved.name == "dot"
            or (resolved / "DOT.md").exists()
            or (resolved / "memory").exists()
            or (resolved / "inbox.json").exists()
            or (resolved / "index.sqlite.events").exists()
        ):
            return resolved
        if resolved.suffix == ".json":
            return resolved.parent / "dot"
        return resolved / "dot"
    return resolve_runtime_home() / "dot"


def _parse_legacy_created_at(raw_at: Any, fallback: float) -> float:
    if isinstance(raw_at, (int, float)):
        return float(raw_at)
    if isinstance(raw_at, str) and raw_at.strip():
        try:
            return datetime.fromisoformat(raw_at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return fallback


class HubEventRateLimitError(RuntimeError):
    """Raised when an event source exceeds its sliding-window hourly quota."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("Dot event source exceeded its sliding-window quota")
        self.retry_after = max(1, int(retry_after))


@dataclass
class HubEventRecord:
    seq: int
    dedupe_key: str
    topic: str
    source: str
    kind: str
    severity: Literal["urgent", "normal", "digest"]
    trust_level: Literal["trusted_internal", "external_untrusted"]
    subscriber: str
    title: str
    summary: str = ""
    url: str = ""
    task_id: str = ""
    workspace_id: str = ""
    card_id: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    deliver_after: float = 0.0
    created_at: float = 0.0
    read: bool = False

    @property
    def id(self) -> str:
        return str(self.payload.get("_legacy_id") or f"e-{self.seq}")

    @property
    def suppressed(self) -> bool:
        return self.deliver_after < 0 or bool(self.payload.get("_suppressed"))

    def to_inbox_dict(self) -> dict[str, Any]:
        text = str(self.payload.get("_text") or "")
        if not text:
            text = (
                f"{self.title} — {self.summary}"
                if (self.title and self.summary and self.title != self.summary)
                else (self.summary or self.title)
            )
        dt = datetime.fromtimestamp(max(self.created_at, 0.0)).astimezone()
        user_payload = {k: v for k, v in self.payload.items() if not k.startswith("_")}
        item: dict[str, Any] = {
            "id": self.id,
            "seq": self.seq,
            "at": dt.isoformat(timespec="seconds"),
            "kind": self.kind,
            "topic": self.topic,
            "source": self.source,
            "severity": self.severity,
            "trust_level": self.trust_level,
            "title": self.title,
            "summary": self.summary,
            "text": text,
            "read": self.read,
            "key": self.dedupe_key,
            "dedupe_key": self.dedupe_key,
            "deliver_after": self.deliver_after,
        }
        if self.task_id:
            item["task_id"] = self.task_id
        if self.workspace_id:
            item["workspace_id"] = self.workspace_id
        if self.card_id:
            item["card_id"] = self.card_id
        if self.url:
            item["url"] = self.url
        event_type = self.payload.get("_event_type")
        if isinstance(event_type, str) and event_type:
            item["event_type"] = event_type
        if user_payload or "event_type" in item:
            item["payload"] = user_payload
        extra_fields = self.payload.get("_extra")
        if isinstance(extra_fields, dict):
            for k, v in extra_fields.items():
                if k not in item:
                    item[k] = v
        return item


def _storage_anchor(anchor_path: Optional[Path] = None) -> Path:
    if anchor_path is not None:
        resolved = Path(anchor_path).expanduser().resolve()
        if (
            resolved.name == "dot"
            or (resolved / "DOT.md").exists()
            or (resolved / "memory").exists()
        ):
            return resolved.parent / "hub_events.json"
        if resolved.suffix == ".json":
            return resolved
        return resolved / "hub_events.json"
    return resolve_runtime_home() / "hub_events.json"


def compute_deliver_after(
    *,
    severity: str,
    kind: str,
    now_epoch: Optional[float] = None,
    local_now: Optional[datetime] = None,
    defer_quiet_window: bool = False,
) -> float:
    """Compute ``deliver_after`` epoch, deferring non-urgent events during 23:30-09:00."""
    ts = time.time() if now_epoch is None else float(now_epoch)
    if severity == "urgent" or kind in _URGENT_KINDS or not defer_quiet_window:
        return ts
    dt = local_now or datetime.fromtimestamp(ts).astimezone()
    clock = dt.timetz().replace(tzinfo=None)
    if clock >= _QUIET_START:
        next_morning = (dt + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
        return next_morning.timestamp()
    if clock < _QUIET_END:
        same_morning = dt.replace(hour=9, minute=0, second=0, microsecond=0)
        return same_morning.timestamp()
    return ts


class HubEventStream:
    """SQLite-backed unified event bus for Hub and Dot."""

    def __init__(self, anchor_path: Optional[Path] = None) -> None:
        self._anchor = anchor_path

    def _open(self) -> AbstractContextManager[sqlite3.Connection]:
        anchor = _storage_anchor(self._anchor)
        return local_storage.connection(anchor)

    def _ensure_tables(self, db: sqlite3.Connection) -> None:
        db.executescript(_HUB_EVENTS_SCHEMA)
        dot_dir = _legacy_dot_dir(self._anchor)
        mig_key = f"hub_events_legacy:{dot_dir.resolve()}"
        if mig_key in _INITIALIZED_DBS:
            return
        with _INIT_LOCK:
            if mig_key in _INITIALIZED_DBS:
                return
            if db.execute("SELECT 1 FROM _migrations WHERE name = ?", (mig_key,)).fetchone():
                _INITIALIZED_DBS.add(mig_key)
                return
            migrated_ok = self._migrate_legacy_sources(db, dot_dir)
            if migrated_ok and dot_dir.exists():
                db.execute("INSERT OR IGNORE INTO _migrations (name) VALUES (?)", (mig_key,))
                db.commit()
                _INITIALIZED_DBS.add(mig_key)

    def _migrate_legacy_sources(self, db: sqlite3.Connection, dot_dir: Path) -> bool:
        """Idempotently import legacy ``dot/inbox.json`` and ``dot/index.sqlite.events:ingress``."""
        if not dot_dir.exists():
            return True
        resolved_dot = dot_dir.resolve()
        inbox_mig_key = f"hub_events_legacy_inbox:{resolved_dot}"
        events_mig_key = f"hub_events_legacy_events:{resolved_dot}"
        migrated_ok = True
        now = time.time()
        imported_keys: set[str] = set()
        inbox_path = dot_dir / "inbox.json"
        inbox_already_migrated = bool(
            db.execute("SELECT 1 FROM _migrations WHERE name = ?", (inbox_mig_key,)).fetchone()
        )
        if inbox_path.is_file() and not inbox_already_migrated:
            try:
                raw_items = json.loads(inbox_path.read_text(encoding="utf-8"))
            except Exception:
                migrated_ok = False
                logger.warning("Failed to parse legacy inbox.json for migration", exc_info=True)
                raw_items = None
            if isinstance(raw_items, list):
                batch_keys: dict[str, tuple[int, bool]] = {}
                for idx, entry in enumerate(raw_items):
                    if not isinstance(entry, dict):
                        continue
                    legacy_id = str(entry.get("id") or "").strip()
                    raw_key = str(entry.get("key") or "").strip()
                    kind = str(entry.get("kind") or "legacy_event")
                    dedupe_key = raw_key or (
                        f"legacy:inbox:{legacy_id}"
                        if legacy_id
                        else f"legacy:inbox:{idx}:{uuid.uuid4().hex[:8]}"
                    )
                    imported_keys.add(dedupe_key)
                    source = str(entry.get("source") or "hub")
                    sev_raw = str(entry.get("severity") or "")
                    severity = (
                        sev_raw
                        if sev_raw in ("urgent", "normal", "digest")
                        else ("urgent" if kind in _URGENT_KINDS else "normal")
                    )
                    trust_level = (
                        "external_untrusted" if kind == "external_event" else "trusted_internal"
                    )
                    text = str(entry.get("text") or "")
                    title, sep, summary = text.partition(" — ")
                    if not sep:
                        title = text[:220] or kind
                        summary = text
                    topic = str(entry.get("topic") or entry.get("event_type") or f"hub.{kind}")
                    created_at = _parse_legacy_created_at(entry.get("at"), now)
                    user_payload = (
                        dict(entry.get("payload") or {})
                        if isinstance(entry.get("payload"), dict)
                        else {}
                    )
                    extra_preserved = {
                        k: v
                        for k, v in entry.items()
                        if k
                        not in {
                            "id",
                            "seq",
                            "at",
                            "kind",
                            "topic",
                            "text",
                            "read",
                            "key",
                            "source",
                            "severity",
                            "event_type",
                            "payload",
                            "url",
                            "task_id",
                            "workspace_id",
                            "card_id",
                        }
                    }
                    payload_dict: dict[str, Any] = {**user_payload, "_text": text}
                    if legacy_id:
                        payload_dict["_legacy_id"] = legacy_id
                    if entry.get("event_type"):
                        payload_dict["_event_type"] = str(entry["event_type"])
                    if extra_preserved:
                        payload_dict["_extra"] = extra_preserved
                    curr_read = bool(entry.get("read"))
                    if curr_read:
                        payload_dict["_explicit_read"] = True
                    if dedupe_key in batch_keys:
                        prev_seq, prev_read = batch_keys[dedupe_key]
                        if prev_read or not curr_read:
                            db.execute("DELETE FROM hub_events WHERE seq = ?", (prev_seq,))
                        else:
                            continue
                    elif db.execute(
                        "SELECT 1 FROM hub_events WHERE dedupe_key = ?", (dedupe_key,)
                    ).fetchone():
                        # Never overwrite a pre-existing live row in hub_events
                        continue
                    cur = db.execute(
                        "INSERT OR IGNORE INTO hub_events ("
                        "dedupe_key, topic, source, kind, severity, trust_level, subscriber, "
                        "title, summary, url, task_id, workspace_id, card_id, payload_json, "
                        "deliver_after, created_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            dedupe_key,
                            topic,
                            source,
                            kind,
                            severity,
                            trust_level,
                            "dot",
                            title[:220] or kind,
                            summary,
                            str(entry.get("url") or ""),
                            str(entry.get("task_id") or ""),
                            str(entry.get("workspace_id") or ""),
                            str(entry.get("card_id") or ""),
                            json.dumps(payload_dict, ensure_ascii=False),
                            created_at,
                            created_at,
                        ),
                    )
                    if cur.lastrowid:
                        batch_keys[dedupe_key] = (int(cur.lastrowid), curr_read)
            if raw_items is not None:
                db.execute("INSERT OR IGNORE INTO _migrations (name) VALUES (?)", (inbox_mig_key,))
                db.commit()
        elif not inbox_path.is_file() and not inbox_already_migrated:
            db.execute("INSERT OR IGNORE INTO _migrations (name) VALUES (?)", (inbox_mig_key,))
            db.commit()

        events_db_path = dot_dir / "index.sqlite.events"
        events_already_migrated = bool(
            db.execute("SELECT 1 FROM _migrations WHERE name = ?", (events_mig_key,)).fetchone()
        )
        if events_db_path.is_file() and not events_already_migrated:
            try:
                with closing(sqlite3.connect(events_db_path)) as legacy_db:
                    has_ingress = legacy_db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ingress'"
                    ).fetchone()
                    rows = (
                        legacy_db.execute(
                            "SELECT key, source, accepted_at FROM ingress ORDER BY accepted_at ASC"
                        ).fetchall()
                        if has_ingress
                        else []
                    )
                for r_key, r_source, r_at in rows:
                    key_str = str(r_key or "").strip()
                    if not key_str or key_str in imported_keys:
                        continue
                    ts = float(r_at) if r_at is not None else now
                    suppressed = float(r_at or 0.0) <= 0.0
                    source_str = str(r_source or "external")
                    payload_json = json.dumps(
                        {"_suppressed": True} if suppressed else {"_explicit_read": True},
                        ensure_ascii=False,
                    )
                    db.execute(
                        "INSERT OR IGNORE INTO hub_events ("
                        "dedupe_key, topic, source, kind, severity, trust_level, subscriber, "
                        "title, summary, url, task_id, workspace_id, card_id, payload_json, "
                        "deliver_after, created_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            key_str,
                            (
                                f"{source_str}.migrated"
                                if not suppressed
                                else f"{source_str}.suppressed"
                            ),
                            source_str,
                            "external_event",
                            "normal",
                            "external_untrusted",
                            "dot",
                            "[migrated]" if not suppressed else "[suppressed]",
                            "",
                            "",
                            "",
                            "",
                            "",
                            payload_json,
                            -1.0 if suppressed else ts,
                            max(ts, 0.0),
                        ),
                    )
                db.execute("INSERT OR IGNORE INTO _migrations (name) VALUES (?)", (events_mig_key,))
                db.commit()
            except Exception:
                migrated_ok = False
                logger.warning(
                    "Failed to migrate legacy index.sqlite.events ingress receipts", exc_info=True
                )
        elif not events_db_path.is_file() and not events_already_migrated:
            db.execute("INSERT OR IGNORE INTO _migrations (name) VALUES (?)", (events_mig_key,))
            db.commit()
        return migrated_ok

    @staticmethod
    def _row_to_record(row: tuple[Any, ...], ack_seq: int, acked_seqs: set[int]) -> HubEventRecord:
        seq = int(row[0])
        try:
            payload = json.loads(row[14] or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except (ValueError, TypeError):
            payload = {}
        explicit_unread = bool(payload.get("_explicit_unread"))
        explicit_read = bool(payload.get("_explicit_read"))
        is_read = explicit_read or (seq in acked_seqs) or (seq <= ack_seq and not explicit_unread)
        return HubEventRecord(
            seq=seq,
            dedupe_key=str(row[1]),
            topic=str(row[2]),
            source=str(row[3]),
            kind=str(row[4]),
            severity=row[5] if row[5] in ("urgent", "normal", "digest") else "normal",
            trust_level=(
                row[6]
                if row[6] in ("trusted_internal", "external_untrusted")
                else "trusted_internal"
            ),
            subscriber=str(row[7]),
            title=str(row[8]),
            summary=str(row[9] or ""),
            url=str(row[10] or ""),
            task_id=str(row[11] or ""),
            workspace_id=str(row[12] or ""),
            card_id=str(row[13] or ""),
            payload=payload,
            deliver_after=float(row[15] or 0.0),
            created_at=float(row[16] or 0.0),
            read=is_read,
        )

    def get_cursor(self, subscriber: str = "dot") -> int:
        with self._open() as db:
            self._ensure_tables(db)
            row = db.execute(
                "SELECT ack_seq FROM hub_event_cursors WHERE subscriber = ?",
                (subscriber,),
            ).fetchone()
            return int(row[0]) if row else 0

    def advance_cursor(self, target_seq: int, subscriber: str = "dot") -> int:
        if target_seq <= 0:
            return self.get_cursor(subscriber)
        now = time.time()
        with self._open() as db, db:
            self._ensure_tables(db)
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT ack_seq FROM hub_event_cursors WHERE subscriber = ?",
                (subscriber,),
            ).fetchone()
            current = int(row[0]) if row else 0
            new_seq = max(current, int(target_seq))
            db.execute(
                "INSERT INTO hub_event_cursors (subscriber, ack_seq, updated_at) "
                "VALUES (?, ?, ?) ON CONFLICT(subscriber) DO UPDATE SET "
                "ack_seq = excluded.ack_seq, updated_at = excluded.updated_at",
                (subscriber, new_seq, now),
            )
            # Clear explicit_unread markers on events <= target_seq
            rows = db.execute(
                "SELECT seq, payload_json FROM hub_events WHERE subscriber = ? AND seq <= ?",
                (subscriber, target_seq),
            ).fetchall()
            for r_seq, raw_payload in rows:
                try:
                    data = json.loads(raw_payload or "{}")
                except ValueError:
                    continue
                if isinstance(data, dict) and data.get("_explicit_unread"):
                    data.pop("_explicit_unread", None)
                    db.execute(
                        "UPDATE hub_events SET payload_json = ? WHERE seq = ?",
                        (json.dumps(data, ensure_ascii=False), r_seq),
                    )
            return new_seq

    def publish(
        self,
        *,
        dedupe_key: str,
        topic: str,
        source: str,
        kind: str,
        title: str,
        summary: str = "",
        severity: Literal["urgent", "normal", "digest"] = "normal",
        trust_level: Literal["trusted_internal", "external_untrusted"] = "trusted_internal",
        subscriber: str = "dot",
        url: str = "",
        task_id: str = "",
        workspace_id: str = "",
        card_id: str = "",
        payload: Optional[dict[str, Any]] = None,
        deliver_after: Optional[float] = None,
        now_epoch: Optional[float] = None,
        enforce_rate_limit: bool = False,
        defer_quiet_window: bool = False,
        allow_republish_when_read: bool = False,
    ) -> tuple[HubEventRecord, bool]:
        """Publish an event to ``hub_events``. Returns ``(record, accepted_new)``."""
        now = time.time() if now_epoch is None else float(now_epoch)
        eff_deliver_after = (
            float(deliver_after)
            if deliver_after is not None
            else compute_deliver_after(
                severity=severity,
                kind=kind,
                now_epoch=now,
                defer_quiet_window=defer_quiet_window,
            )
        )
        payload_dict = dict(payload or {})
        with self._open() as db, db:
            self._ensure_tables(db)
            db.execute("BEGIN IMMEDIATE")
            c_row = db.execute(
                "SELECT ack_seq FROM hub_event_cursors WHERE subscriber = ?",
                (subscriber,),
            ).fetchone()
            ack_seq = int(c_row[0]) if c_row else 0
            existing = db.execute(
                "SELECT seq, dedupe_key, topic, source, kind, severity, trust_level, subscriber, "
                "title, summary, url, task_id, workspace_id, card_id, payload_json, "
                "deliver_after, created_at FROM hub_events WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
            if existing is not None:
                rec = self._row_to_record(existing, ack_seq, set())
                if allow_republish_when_read and rec.read and not rec.suppressed:
                    # Legacy add_inbox semantics: if a key was already read and a new event
                    # arrives with the same key, create a fresh unread entry by re-inserting.
                    db.execute("DELETE FROM hub_events WHERE seq = ?", (rec.seq,))
                else:
                    return rec, False

            if enforce_rate_limit and eff_deliver_after >= 0:
                count, oldest = db.execute(
                    "SELECT count(*), min(created_at) FROM hub_events "
                    "WHERE source = ? AND created_at > ? AND deliver_after >= 0",
                    (source, now - _WINDOW_SECONDS),
                ).fetchone()
                if int(count or 0) >= EVENTS_PER_HOUR and oldest is not None:
                    retry_after = max(1, math.ceil(float(oldest) + _WINDOW_SECONDS - now))
                    raise HubEventRateLimitError(retry_after)

            payload_json = json.dumps(payload_dict, ensure_ascii=False)
            cur = db.execute(
                "INSERT INTO hub_events ("
                "dedupe_key, topic, source, kind, severity, trust_level, subscriber, "
                "title, summary, url, task_id, workspace_id, card_id, payload_json, "
                "deliver_after, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    dedupe_key,
                    topic,
                    source,
                    kind,
                    severity,
                    trust_level,
                    subscriber,
                    title,
                    summary,
                    url,
                    task_id,
                    workspace_id,
                    card_id,
                    payload_json,
                    eff_deliver_after,
                    now,
                ),
            )
            seq = int(cur.lastrowid or 0)
            # Enforce passive inbox cap for non-wake external events
            if (
                trust_level == "external_untrusted"
                and severity != "urgent"
                and eff_deliver_after >= 0
            ):
                self._trim_passive_pool(db, subscriber, ack_seq)
            row = db.execute(
                "SELECT seq, dedupe_key, topic, source, kind, severity, trust_level, subscriber, "
                "title, summary, url, task_id, workspace_id, card_id, payload_json, "
                "deliver_after, created_at FROM hub_events WHERE seq = ?",
                (seq,),
            ).fetchone()
            assert row is not None
            return self._row_to_record(row, ack_seq, set()), True

    def _trim_passive_pool(self, db: sqlite3.Connection, subscriber: str, ack_seq: int) -> None:
        rows = db.execute(
            "SELECT seq, payload_json FROM hub_events "
            "WHERE subscriber = ? AND deliver_after >= 0 "
            "AND trust_level = 'external_untrusted' AND severity != 'urgent' "
            "ORDER BY seq ASC",
            (subscriber,),
        ).fetchall()
        unread_seqs: list[tuple[int, dict[str, Any]]] = []
        for r_seq, raw_payload in rows:
            try:
                data = json.loads(raw_payload or "{}")
            except ValueError:
                data = {}
            if not isinstance(data, dict):
                data = {}
            explicit_unread = bool(data.get("_explicit_unread"))
            explicit_read = bool(data.get("_explicit_read"))
            is_read = explicit_read or (int(r_seq) <= ack_seq and not explicit_unread)
            if not is_read:
                unread_seqs.append((int(r_seq), data))
        if len(unread_seqs) > PASSIVE_INBOX_LIMIT:
            for r_seq, data in unread_seqs[: len(unread_seqs) - PASSIVE_INBOX_LIMIT]:
                data["_explicit_read"] = True
                data.pop("_explicit_unread", None)
                db.execute(
                    "UPDATE hub_events SET payload_json = ? WHERE seq = ?",
                    (json.dumps(data, ensure_ascii=False), r_seq),
                )

    def record_suppressed(
        self,
        *,
        source: str,
        dedupe_key: str,
        topic: str = "external.suppressed",
        subscriber: str = "dot",
    ) -> bool:
        """Record a suppressed event receipt consuming 0 hourly source quota."""
        if not source or not dedupe_key:
            return False
        _, created = self.publish(
            dedupe_key=dedupe_key,
            topic=topic,
            source=source,
            kind="suppressed",
            title="suppressed",
            summary="",
            severity="digest",
            trust_level="external_untrusted",
            subscriber=subscriber,
            payload={"_suppressed": True},
            deliver_after=-1.0,
            now_epoch=0.0,
            enforce_rate_limit=False,
        )
        return created

    def has_receipt(self, dedupe_key: str) -> bool:
        if not dedupe_key:
            return False
        with self._open() as db:
            self._ensure_tables(db)
            row = db.execute(
                "SELECT 1 FROM hub_events WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
            return bool(row)

    def list_events(
        self,
        *,
        subscriber: str = "dot",
        unread_only: bool = True,
        due_only: bool = False,
        now_epoch: Optional[float] = None,
    ) -> list[HubEventRecord]:
        now = time.time() if now_epoch is None else float(now_epoch)
        with self._open() as db:
            self._ensure_tables(db)
            c_row = db.execute(
                "SELECT ack_seq FROM hub_event_cursors WHERE subscriber = ?",
                (subscriber,),
            ).fetchone()
            ack_seq = int(c_row[0]) if c_row else 0
            rows = db.execute(
                "SELECT seq, dedupe_key, topic, source, kind, severity, trust_level, subscriber, "
                "title, summary, url, task_id, workspace_id, card_id, payload_json, "
                "deliver_after, created_at FROM hub_events "
                "WHERE subscriber = ? AND deliver_after >= 0 ORDER BY seq ASC",
                (subscriber,),
            ).fetchall()
        records: list[HubEventRecord] = []
        for row in rows:
            rec = self._row_to_record(row, ack_seq, set())
            if rec.suppressed:
                continue
            if unread_only and rec.read:
                continue
            if due_only and rec.deliver_after > now:
                continue
            records.append(rec)
        return records

    def mark_read(
        self,
        ids: Optional[Iterable[str | int]] = None,
        *,
        subscriber: str = "dot",
    ) -> int:
        wanted: Optional[set[str]] = (
            {str(item) for item in ids if item is not None} if ids is not None else None
        )
        now = time.time()
        with self._open() as db, db:
            self._ensure_tables(db)
            db.execute("BEGIN IMMEDIATE")
            c_row = db.execute(
                "SELECT ack_seq FROM hub_event_cursors WHERE subscriber = ?",
                (subscriber,),
            ).fetchone()
            ack_seq = int(c_row[0]) if c_row else 0
            rows = db.execute(
                "SELECT seq, dedupe_key, topic, source, kind, severity, trust_level, subscriber, "
                "title, summary, url, task_id, workspace_id, card_id, payload_json, "
                "deliver_after, created_at FROM hub_events "
                "WHERE subscriber = ? AND deliver_after >= 0 ORDER BY seq ASC",
                (subscriber,),
            ).fetchall()
            records = [self._row_to_record(row, ack_seq, set()) for row in rows]
            count = 0
            for rec in records:
                if rec.read:
                    continue
                if wanted is None or rec.id in wanted or str(rec.seq) in wanted:
                    data = dict(rec.payload)
                    data["_explicit_read"] = True
                    data.pop("_explicit_unread", None)
                    db.execute(
                        "UPDATE hub_events SET payload_json = ? WHERE seq = ?",
                        (json.dumps(data, ensure_ascii=False), rec.seq),
                    )
                    rec.read = True
                    count += 1
            # Advance ack_seq across contiguous read prefix
            contiguous = ack_seq
            for rec in records:
                if rec.read and rec.seq > contiguous:
                    contiguous = rec.seq
                elif not rec.read:
                    break
            if wanted is None and records:
                contiguous = max(contiguous, records[-1].seq)
            if contiguous > ack_seq:
                db.execute(
                    "INSERT INTO hub_event_cursors (subscriber, ack_seq, updated_at) "
                    "VALUES (?, ?, ?) ON CONFLICT(subscriber) DO UPDATE SET "
                    "ack_seq = excluded.ack_seq, updated_at = excluded.updated_at",
                    (subscriber, contiguous, now),
                )
            return count

    def mark_unread(
        self,
        ids: Iterable[str | int],
        *,
        subscriber: str = "dot",
    ) -> int:
        wanted = {str(item) for item in ids if item is not None}
        if not wanted:
            return 0
        now = time.time()
        with self._open() as db, db:
            self._ensure_tables(db)
            db.execute("BEGIN IMMEDIATE")
            c_row = db.execute(
                "SELECT ack_seq FROM hub_event_cursors WHERE subscriber = ?",
                (subscriber,),
            ).fetchone()
            ack_seq = int(c_row[0]) if c_row else 0
            rows = db.execute(
                "SELECT seq, dedupe_key, topic, source, kind, severity, trust_level, subscriber, "
                "title, summary, url, task_id, workspace_id, card_id, payload_json, "
                "deliver_after, created_at FROM hub_events "
                "WHERE subscriber = ? AND deliver_after >= 0 ORDER BY seq ASC",
                (subscriber,),
            ).fetchall()
            records = [self._row_to_record(row, ack_seq, set()) for row in rows]
            count = 0
            min_reopened_seq: Optional[int] = None
            for rec in records:
                if rec.read and (rec.id in wanted or str(rec.seq) in wanted):
                    data = dict(rec.payload)
                    data.pop("_explicit_read", None)
                    data["_explicit_unread"] = True
                    db.execute(
                        "UPDATE hub_events SET payload_json = ? WHERE seq = ?",
                        (json.dumps(data, ensure_ascii=False), rec.seq),
                    )
                    rec.read = False
                    count += 1
                    if min_reopened_seq is None or rec.seq < min_reopened_seq:
                        min_reopened_seq = rec.seq
            if min_reopened_seq is not None and min_reopened_seq <= ack_seq:
                new_ack = max(0, min_reopened_seq - 1)
                # Ensure earlier read events stay marked read even after cursor rollback
                for rec in records:
                    if rec.seq > new_ack and rec.read:
                        data = dict(rec.payload)
                        if not data.get("_explicit_read"):
                            data["_explicit_read"] = True
                            db.execute(
                                "UPDATE hub_events SET payload_json = ? WHERE seq = ?",
                                (json.dumps(data, ensure_ascii=False), rec.seq),
                            )
                db.execute(
                    "INSERT INTO hub_event_cursors (subscriber, ack_seq, updated_at) "
                    "VALUES (?, ?, ?) ON CONFLICT(subscriber) DO UPDATE SET "
                    "ack_seq = excluded.ack_seq, updated_at = excluded.updated_at",
                    (subscriber, new_ack, now),
                )
            return count


def get_hub_event_stream(anchor_path: Optional[Path] = None) -> HubEventStream:
    return HubEventStream(anchor_path)
