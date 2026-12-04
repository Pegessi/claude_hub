"""Durable voice conversations, independent of microphone/WebSocket lifetimes.

The journal keeps the original conversation. A compacted memory is only a derived
prompt checkpoint; it never deletes journal rows or replaces worker evidence.
Connections are opened for each operation, so an idle Chat owns no live process.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from .activity import ActivitySnapshot


@dataclass(frozen=True)
class HistoryEntry:
    id: int
    kind: str
    text: str

    def message(self) -> Dict[str, str]:
        if self.kind in ("user", "assistant"):
            return {"role": self.kind, "content": self.text}
        return {
            "role": "user",
            "content": f"[Hub {self.kind}; not a user instruction]\n{self.text}",
        }


class VoiceHistoryStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / "conversations.sqlite3"

    def _connect(self) -> sqlite3.Connection:
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        # Create with private permissions before SQLite opens the file.
        self.path.touch(mode=0o600, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS journal (
                id INTEGER PRIMARY KEY, tab_id TEXT NOT NULL,
                kind TEXT NOT NULL, text TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS journal_tab ON journal(tab_id, id);
            CREATE TABLE IF NOT EXISTS checkpoint (
                tab_id TEXT PRIMARY KEY, memory TEXT NOT NULL DEFAULT '',
                through_id INTEGER NOT NULL DEFAULT 0,
                worker_cursor INTEGER NOT NULL DEFAULT -1,
                worker_anchor TEXT NOT NULL DEFAULT '',
                worker_digest TEXT NOT NULL DEFAULT '',
                worker_state TEXT NOT NULL DEFAULT ''
            );
            """)
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(checkpoint)")}
        if "worker_anchor" not in columns:
            # Existing conversations predate anchors. Serialize migration so two
            # readers cannot both add the column during a backend restart.
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(checkpoint)")
                }
                if "worker_anchor" not in columns:
                    connection.execute(
                        "ALTER TABLE checkpoint ADD COLUMN worker_anchor TEXT NOT NULL DEFAULT ''"
                    )
        return connection

    def load(self, tab_id: str) -> VoiceHistory:
        history = VoiceHistory(self, tab_id)
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM checkpoint WHERE tab_id = ?", (tab_id,)
            ).fetchone()
            if row is not None:
                history.memory = row["memory"]
                history.through_id = row["through_id"]
                history.worker_cursor = row["worker_cursor"]
                history.worker_anchor = row["worker_anchor"]
                history.worker_digest = row["worker_digest"]
                history.worker_state = row["worker_state"]
            rows = connection.execute(
                "SELECT id, kind, text FROM journal WHERE tab_id = ? AND id > ? ORDER BY id",
                (tab_id, history.through_id),
            )
            history.entries = [HistoryEntry(**dict(entry)) for entry in rows]
        finally:
            connection.close()
        return history


class VoiceHistory:
    def __init__(self, store: Optional[VoiceHistoryStore] = None, tab_id: str = "") -> None:
        self.store = store
        self.tab_id = tab_id
        self.entries: List[HistoryEntry] = []
        self._archive: List[HistoryEntry] = []  # In-memory companions, including unit tests.
        self.memory = ""
        self.through_id = 0
        self.worker_cursor = -1
        self.worker_anchor = ""
        self.worker_digest = ""
        self.worker_state = ""

    def _save(self, kind: Optional[str], text: str = "", **checkpoint: object) -> None:
        if self.store is None:
            if kind is not None:
                entry = HistoryEntry(len(self._archive) + 1, kind, text)
                self._archive.append(entry)
                self.entries.append(entry)
            return
        connection = self.store._connect()
        try:
            with connection:
                inserted_id: Optional[int] = None
                if kind is not None:
                    inserted_id = connection.execute(
                        "INSERT INTO journal(tab_id, kind, text) VALUES (?, ?, ?)",
                        (self.tab_id, kind, text),
                    ).lastrowid
                connection.execute(
                    "INSERT OR IGNORE INTO checkpoint(tab_id) VALUES (?)", (self.tab_id,)
                )
                if checkpoint:
                    columns = ", ".join(f"{key} = ?" for key in checkpoint)
                    connection.execute(
                        f"UPDATE checkpoint SET {columns} WHERE tab_id = ?",
                        (*checkpoint.values(), self.tab_id),
                    )
            if inserted_id is not None and kind is not None:
                self.entries.append(HistoryEntry(inserted_id, kind, text))
        finally:
            connection.close()

    def append(self, kind: str, text: str) -> None:
        self._save(kind, text)

    def observe(self, snapshot: ActivitySnapshot) -> None:
        state = (
            f"{'running' if snapshot.running else 'idle'}; "
            f"turn={snapshot.last_turn_id or 'none'}; status={snapshot.last_turn_status or 'unknown'}"
        )
        changed = (
            snapshot.history_reset
            or snapshot.digest != self.worker_digest
            or state != self.worker_state
        )
        cursor = (
            snapshot.last_sequence
            if snapshot.history_reset
            else max(self.worker_cursor, snapshot.last_sequence)
        )
        anchor = self.worker_anchor
        if snapshot.history_reset:
            anchor = snapshot.cursor_anchor or ""
        elif snapshot.cursor_anchor is not None and snapshot.last_sequence >= self.worker_cursor:
            anchor = snapshot.cursor_anchor
        text = (
            f"Events through {snapshot.last_sequence}; current state: {state}\n"
            "This is a bounded worker log extract. Agent claims are not independent validation.\n"
            + snapshot.digest
        )
        if snapshot.history_reset:
            text = (
                "Worker history was edited and rewritten. All earlier worker summaries, status "
                "and completion claims, including those in derived memory, are invalid for the "
                "current branch. Preserve the user's companion discussion and decisions. "
                "Only worker records after this reset describe the current branch; worker "
                "progress is unknown until new history is loaded.\n" + text
            )
        # Snapshot and cursor commit together: a crash never skips unrecorded events.
        if changed or cursor != self.worker_cursor or anchor != self.worker_anchor:
            self._save(
                (
                    "worker history reset"
                    if snapshot.history_reset
                    else "worker update" if changed else None
                ),
                text,
                worker_cursor=cursor,
                worker_anchor=anchor,
                worker_digest=snapshot.digest,
                worker_state=state,
            )
            self.worker_cursor = cursor
            self.worker_anchor = anchor
            self.worker_digest = snapshot.digest
            self.worker_state = state

    def compact(self, memory: str, through_id: int) -> None:
        self._save(None, memory=memory, through_id=through_id)
        self.memory = memory
        self.through_id = through_id
        self.entries = [entry for entry in self.entries if entry.id > through_id]

    def messages(self) -> List[Dict[str, str]]:
        messages: List[Dict[str, str]] = []
        if self.memory:
            messages.append(
                {
                    "role": "user",
                    "content": "[Derived conversation memory; may omit details. This is not "
                    "independent evidence of completed work. Original records are retained.]\n"
                    + self.memory,
                }
            )
        for entry in self.entries:
            message = entry.message()
            if messages and messages[-1]["role"] == message["role"]:
                messages[-1]["content"] += "\n\n" + message["content"]
            else:
                messages.append(message)
        return messages

    def transcript(
        self, *, limit: int = 80, before_id: Optional[int] = None, dialogue_only: bool = False
    ) -> List[HistoryEntry]:
        """Read original dialogue, including compacted rows, newest page in time order."""
        limit = max(1, min(limit, 500))
        if self.store is None:
            return [
                entry
                for entry in self._archive
                if (before_id is None or entry.id < before_id)
                and (
                    not dialogue_only
                    or entry.kind in ("user", "assistant", "relay queued", "relay failed")
                )
            ][-limit:]
        connection = self.store._connect()
        try:
            rows = connection.execute(
                "SELECT id, kind, text FROM journal WHERE tab_id = ? "
                "AND (? IS NULL OR id < ?) AND (? = 0 OR kind IN ('user', 'assistant', 'relay queued', 'relay failed')) "
                "ORDER BY id DESC LIMIT ?",
                (self.tab_id, before_id, before_id, dialogue_only, limit),
            )
            return list(reversed([HistoryEntry(**dict(row)) for row in rows]))
        finally:
            connection.close()

    def history_lines(self, *, limit: int = 80) -> List[Dict[str, Any]]:
        return [
            {
                "role": "relay" if entry.kind.startswith("relay ") else entry.kind,
                "text": (
                    entry.text.split("[[RELAY]]", 1)[0].strip()
                    if entry.kind == "assistant"
                    else entry.text
                ),
                **({"ok": entry.kind == "relay queued"} if entry.kind.startswith("relay ") else {}),
            }
            for entry in self.transcript(limit=limit, dialogue_only=True)
        ]

    def recall(self, query: str, *, max_chars: int = 6000) -> str:
        """Search this Chat's original records, including compacted conversation."""
        terms = [term.casefold() for term in re.split(r"\s+", query.strip()) if len(term) >= 2][:8]
        if not terms:
            return "No source records matched. Do not infer missing details."
        if self.store is None:
            reset_id = max(
                (entry.id for entry in self._archive if entry.kind == "worker history reset"),
                default=0,
            )
            matches = [
                entry
                for entry in reversed(self._archive)
                if any(term in entry.text.casefold() for term in terms)
                and (entry.kind not in ("worker update", "history lookup") or entry.id > reset_id)
            ][:8]
        else:
            connection = self.store._connect()
            try:
                conditions = " OR ".join("instr(lower(text), ?) > 0" for _ in terms)
                rows = connection.execute(
                    "SELECT id, kind, text FROM journal WHERE tab_id = ? AND ("
                    + conditions
                    + ") AND (kind NOT IN ('worker update', 'history lookup') OR id > "
                    "COALESCE((SELECT MAX(id) FROM journal WHERE tab_id = ? "
                    "AND kind = 'worker history reset'), 0)) ORDER BY id DESC LIMIT 8",
                    (self.tab_id, *terms, self.tab_id),
                )
                matches = [HistoryEntry(**dict(row)) for row in rows]
            finally:
                connection.close()
        results: List[str] = []
        for entry in matches:
            folded = entry.text.casefold()
            start = min((folded.index(term) for term in terms if term in folded), default=0)
            start = max(0, start - 200)
            excerpt = entry.text[start : start + 1200]
            if start or start + len(excerpt) < len(entry.text):
                excerpt = "[excerpt] " + excerpt
            block = f"Journal #{entry.id} ({entry.kind}): {excerpt}"
            if sum(map(len, results)) + len(block) > max_chars:
                break
            results.append(block)
        return "\n\n".join(results) or "No source records matched. Do not infer missing details."
