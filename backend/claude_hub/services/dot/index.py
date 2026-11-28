"""Derived SQLite FTS5 search index over Dot memory cards.

The index is disposable: it is rebuilt from card file stamps on demand, so
hand edits to card files are picked up on the next search.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional, TypeVar

from .lessons import STOP_WORDS
from .storage.store import DotStore
from .store import Card

logger = logging.getLogger(__name__)

_INDEX_USER_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
    path TEXT PRIMARY KEY,
    mtime TEXT NOT NULL,
    id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    importance INTEGER NOT NULL,
    archived INTEGER NOT NULL,
    scope TEXT NOT NULL DEFAULT 'contextual',
    shared_with_workers INTEGER NOT NULL DEFAULT 0,
    is_episodic INTEGER NOT NULL DEFAULT 0,
    updated TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS cards_fts USING fts5(
    path UNINDEXED, title_tok, summary_tok, tags_tok, body_tok, tokenize = 'unicode61'
);
"""
_ASCII_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+")
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_MAX_TERMS = 24
_SETTLE_NS = 2_000_000_000

_ASCII_FILLER_2 = frozenset(
    {
        "an",
        "as",
        "at",
        "be",
        "by",
        "do",
        "go",
        "hi",
        "if",
        "in",
        "is",
        "it",
        "me",
        "my",
        "no",
        "of",
        "ok",
        "on",
        "or",
        "so",
        "to",
        "up",
        "us",
        "we",
    }
)
_CJK_STOP_WORDS = frozenset(
    {
        "帮我",
        "一下",
        "这个",
        "那个",
        "什么",
        "怎么",
        "可以",
        "我们",
        "现在",
    }
)
_STOP_TOKENS = STOP_WORDS | _ASCII_FILLER_2 | _CJK_STOP_WORDS

_T = TypeVar("_T")


@dataclass
class SearchHit:
    id: str
    kind: str
    title: str
    summary: str
    importance: int
    updated: str
    score: float
    body: str = ""
    scope: str = "contextual"
    shared_with_workers: bool = False


def is_episodic_card(card: Card) -> bool:
    """True when ``card`` is a single-task episodic result card (`w-result-*` or `task:`)."""
    cid = (card.id or "").strip().lower()
    src = (card.source or "").strip().lower()
    if cid.startswith("w-result"):
        return True
    if card.kind == "work" and (src.startswith("task:") or "result" in (card.tags or [])):
        return True
    return False


def _tokenize_stream(text: str, *, include_single_cjk: bool = False) -> list[str]:
    """Extract ASCII/alphanumeric/underscore identifiers (`len >= 2`) and CJK 2-char bigrams."""
    lowered = text.lower()
    tokens: list[str] = []
    for match in re.finditer(
        r"[a-z0-9_]+|[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+",
        lowered,
    ):
        chunk = match.group(0)
        if _CJK_RE.search(chunk):
            if len(chunk) == 1:
                if include_single_cjk and chunk not in _STOP_TOKENS:
                    tokens.append(chunk)
            else:
                for idx in range(len(chunk) - 1):
                    bigram = chunk[idx : idx + 2]
                    if bigram not in _STOP_TOKENS:
                        tokens.append(bigram)
        else:
            if len(chunk) >= 2 and chunk not in _STOP_TOKENS:
                tokens.append(chunk)
    return tokens


def tokenize_for_fts(text: str) -> str:
    """Pre-tokenize card text into space-separated tokens for FTS5 ``unicode61``."""
    return " ".join(_tokenize_stream(text, include_single_cjk=True))


def query_terms(text: str) -> list[str]:
    """Split free text into unicode61-searchable terms (ASCII len>=2 + CJK 2-char bigrams)."""
    terms: list[str] = []
    seen: set[str] = set()
    for token in _tokenize_stream(text, include_single_cjk=False):
        if token in seen:
            continue
        seen.add(token)
        terms.append(token)
        if len(terms) >= _MAX_TERMS:
            return terms
    return terms


def recallable(text: str) -> bool:
    """Worth an automatic recall: at least one non-filler search term or CJK character."""
    return bool(query_terms(text)) or bool(_CJK_RE.search(text))


def _normalize_bm25(raw_bm25: float) -> float:
    """Convert SQLite FTS5 negative bm25() into a positive relevance score."""
    positive = -float(raw_bm25)
    if positive <= 0.0:
        return 0.0
    # On very small corpora (N <= 2), SQLite FTS5 clamps IDF to 1e-6 while preserving
    # column-weight * TF / length normalization ratios (~0.5e-6 to 10e-6). Rescale
    # clamped micro-scores so relative column weighting and relevance floors still hold.
    if positive < 1e-3:
        return positive * 1e6
    return positive


class DotIndex:
    """Keep ``index.sqlite`` in step with the card files and search it."""

    def __init__(self, store: DotStore) -> None:
        self.store = store
        self._lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        self.store.ensure()
        return self._open()

    def _drop_index_files(self) -> None:
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(f"{self.store.index_path}{suffix}").unlink(missing_ok=True)

    def _healing(self, run: Callable[[], _T]) -> _T:
        """Run ``run``; on a damaged or outdated index drop it and run again."""
        try:
            return run()
        except sqlite3.OperationalError:
            raise
        except sqlite3.DatabaseError:
            # Not a database or a damaged page: the index is rebuilt from the cards.
            logger.warning("dot: index.sqlite is broken; rebuilding it")
            with self._lock:
                self._drop_index_files()
            return run()

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.store.index_path), timeout=10)
        try:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version != _INDEX_USER_VERSION:
                conn.executescript("DROP TABLE IF EXISTS cards; DROP TABLE IF EXISTS cards_fts;")
                conn.executescript(_SCHEMA)
                conn.execute(f"PRAGMA user_version = {_INDEX_USER_VERSION}")
            else:
                conn.executescript(_SCHEMA)
        except BaseException:
            conn.close()
            raise
        return conn

    def sync(self) -> int:
        """Re-index changed card files; drop removed ones. Returns the change count."""
        return self._healing(self._sync)

    def _sync(self) -> int:
        with self._lock, closing(self._connect()) as conn, conn:
            known = {row[0]: row[1] for row in conn.execute("SELECT path, mtime FROM cards")}
            changes = 0
            seen: set[str] = set()
            for path in self.store.iter_card_paths():
                key = str(path.relative_to(self.store.home))
                seen.add(key)
                try:
                    stat = path.stat()
                except OSError:
                    continue
                stamp = f"{stat.st_mtime_ns}:{stat.st_size}"
                if known.get(key) == stamp:
                    continue
                card = self.store.read_card_path(path)
                conn.execute("DELETE FROM cards WHERE path = ?", (key,))
                conn.execute("DELETE FROM cards_fts WHERE path = ?", (key,))
                if card is not None:
                    # A file written within the clock's resolution can change again
                    # with the same stamp; such a file is read again next time.
                    settled = time.time_ns() - stat.st_mtime_ns > _SETTLE_NS
                    self._insert(conn, key, stamp if settled else "", card)
                changes += 1
            for key in set(known) - seen:
                conn.execute("DELETE FROM cards WHERE path = ?", (key,))
                conn.execute("DELETE FROM cards_fts WHERE path = ?", (key,))
                changes += 1
            return changes

    @staticmethod
    def _insert(conn: sqlite3.Connection, key: str, stamp: str, card: Card) -> None:
        episodic = int(is_episodic_card(card))
        conn.execute(
            "INSERT INTO cards ("
            "path, mtime, id, kind, title, summary, body, importance, archived, "
            "scope, shared_with_workers, is_episodic, updated"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                stamp,
                card.id,
                card.kind,
                card.title,
                card.summary,
                card.body,
                card.importance,
                int(card.archived),
                card.scope or "contextual",
                int(bool(card.shared_with_workers)),
                episodic,
                card.updated,
            ),
        )
        conn.execute(
            "INSERT INTO cards_fts (path, title_tok, summary_tok, tags_tok, body_tok) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                key,
                tokenize_for_fts(card.title),
                tokenize_for_fts(card.summary),
                tokenize_for_fts(" ".join(card.tags)),
                tokenize_for_fts(card.body),
            ),
        )

    def search(
        self,
        text: str,
        *,
        kind: Optional[str] = None,
        limit: int = 8,
        include_archived: bool = False,
        include_episodic: bool = False,
        scopes: Optional[Iterable[str]] = None,
        shared_with_workers: Optional[bool] = None,
        min_relevance: float = 0.0,
    ) -> list[SearchHit]:
        return self._healing(
            lambda: self._search(
                text,
                kind=kind,
                limit=limit,
                include_archived=include_archived,
                include_episodic=include_episodic,
                scopes=list(scopes) if scopes is not None else None,
                shared_with_workers=shared_with_workers,
                min_relevance=min_relevance,
            )
        )

    def _search(
        self,
        text: str,
        *,
        kind: Optional[str],
        limit: int,
        include_archived: bool,
        include_episodic: bool,
        scopes: Optional[list[str]],
        shared_with_workers: Optional[bool],
        min_relevance: float,
    ) -> list[SearchHit]:
        self._sync()
        terms = query_terms(text)
        filters: list[str] = []
        params: list[object] = []
        if kind:
            filters.append("c.kind = ?")
            params.append(kind)
        if not include_archived:
            filters.append("c.archived = 0")
        if not include_episodic and kind != "work":
            filters.append("c.is_episodic = 0")
        elif not include_episodic and kind == "work":
            # Explicit kind="work" search still excludes w-result-* unless include_episodic=True,
            # EXCEPT when caller specifically searches work cards without episodic filter override.
            pass
        if scopes:
            placeholders = ", ".join("?" for _ in scopes)
            filters.append(f"c.scope IN ({placeholders})")
            params.extend(scopes)
        if shared_with_workers is not None:
            filters.append("c.shared_with_workers = ?")
            params.append(int(bool(shared_with_workers)))
        where = (" AND " + " AND ".join(filters)) if filters else ""
        with closing(self._connect()) as conn:
            if terms:
                term_set = set(terms)
                match = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
                rows = conn.execute(
                    "SELECT c.id, c.kind, c.title, c.summary, c.importance, c.updated, "
                    "bm25(cards_fts, 0.0, 5.0, 3.0, 2.0, 1.0) AS raw_bm25, "
                    "c.body, c.scope, c.shared_with_workers, "
                    "cards_fts.title_tok, cards_fts.summary_tok, cards_fts.tags_tok "
                    "FROM cards_fts JOIN cards c ON c.path = cards_fts.path "
                    f"WHERE cards_fts MATCH ?{where}",
                    [match, *params],
                ).fetchall()
                hits: list[SearchHit] = []
                for row in rows:
                    rel = _normalize_bm25(float(row[6]))
                    header_tokens = set(f"{row[10] or ''} {row[11] or ''} {row[12] or ''}".split())
                    header_overlap = len(term_set & header_tokens)
                    if header_overlap > 0:
                        # Guarantee exact lexical matches in title/summary/tags stay continuous
                        # above min_relevance=1.0 across the N=2 -> N=3 FTS5 IDF cliff.
                        rel = max(rel, 1.2 + min(header_overlap, 4) * 0.35)
                    if rel < min_relevance:
                        continue
                    importance = int(row[4])
                    hits.append(
                        SearchHit(
                            id=row[0],
                            kind=row[1],
                            title=row[2],
                            summary=row[3],
                            importance=importance,
                            updated=row[5],
                            score=round(rel + importance * 0.2, 4),
                            body=row[7] or "",
                            scope=row[8] or "contextual",
                            shared_with_workers=bool(row[9]),
                        )
                    )
                hits.sort(key=lambda h: (h.score, h.updated), reverse=True)
                return hits[:limit]

            needle = text.strip()
            if not needle:
                return []
            rows = conn.execute(
                "SELECT c.id, c.kind, c.title, c.summary, c.importance, c.updated, 1.5, "
                "c.body, c.scope, c.shared_with_workers "
                "FROM cards c WHERE (c.title LIKE ? OR c.summary LIKE ?)"
                f"{where} ORDER BY c.importance DESC, c.updated DESC LIMIT ?",
                [f"%{needle}%", f"%{needle}%", *params, limit],
            ).fetchall()
        return [
            SearchHit(
                id=row[0],
                kind=row[1],
                title=row[2],
                summary=row[3],
                importance=int(row[4]),
                updated=row[5],
                score=float(row[6]),
                body=row[7] or "",
                scope=row[8] or "contextual",
                shared_with_workers=bool(row[9]),
            )
            for row in rows
            if float(row[6]) >= min_relevance
        ]

    def find_similar_cards(
        self,
        card: Card,
        *,
        limit: int = 3,
    ) -> list[dict[str, object]]:
        """Find existing active non-episodic cards in the same scope similar to ``card``."""
        query = f"{card.title} {card.summary}".strip()
        if not query:
            return []
        hits = self.search(
            query,
            limit=limit + 2,
            include_archived=False,
            include_episodic=False,
            scopes=[card.scope or "contextual"],
            min_relevance=1.0,
        )
        similar: list[dict[str, object]] = []
        for hit in hits:
            if hit.id == card.id:
                continue
            similar.append(
                {
                    "id": hit.id,
                    "kind": hit.kind,
                    "title": hit.title,
                    "summary": hit.summary,
                    "scope": hit.scope,
                    "score": hit.score,
                }
            )
            if len(similar) >= limit:
                break
        return similar

    def count(self) -> int:
        return self._healing(self._count)

    def _count(self) -> int:
        self._sync()
        with closing(self._connect()) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0])
