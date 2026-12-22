"""Fast global search over existing storage.sqlite3 (chats, tasks, branches, MR/Arena links)."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from itertools import islice, zip_longest
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from ..auth.dependencies import get_current_user
from ..models import AgentReport, Workspace, WorkspaceTask, WorkspaceTaskStatus
from ..services import chat_sidebar_preferences, ttyd_manager, workspace_manager
from ..services.agent_stream.store import (
    StreamSummary,
    _state_root,
    read_stream_summaries_batch_sync,
)
from ..services.local_storage import connection, storage_location, unpack
from ..services.search_links import (
    _AggregatedLink,
    _classify_link_match,
    _extract_links_from_blobs,
    _extract_links_with_context,
    _extract_urls,
    _ExtractedLink,
    _finalize_link_hits,
    _make_snippet,
    _peek_mr_snapshot,
    _record_link_candidate,
)
from ..services.terminal_runtime.manager.status import tab_stream_identity
from .tabs import _resolve_display_workspaces_sync, _workspaces_cache_fingerprint

router = APIRouter(prefix="/api/search", tags=["search"], dependencies=[Depends(get_current_user)])
Scope = Literal["all", "chats", "tasks", "links"]

_MAX_REPORT_TEXT_CACHE_BYTES = 32 * 1024 * 1024
_STREAM_LOOKUP_BATCH_SIZE = 32


@dataclass(frozen=True, slots=True)
class _TabRecord:
    """Lightweight immutable snapshot of a tab process without Pydantic schema overhead."""

    id: str
    name: str
    cwd: str | None
    archived: bool
    archived_at: datetime | None
    created_at: datetime | None
    last_viewed_at: datetime | None
    workspace_id: str | None
    workspace_name: str | None
    workspace_role: str | None
    managed_session_id: str | None


@dataclass(frozen=True, slots=True)
class _IndexedTask:
    sig: tuple[Any, ...]
    task_id: str
    workspace_id: str
    title: str
    branch: str | None
    cwd: str | None
    status_label: str
    is_pending_approval: bool
    updated_at_iso: str
    updated_ts: float
    title_branch_folded: str
    fields_folded: str
    snippet_fields: tuple[str, ...]
    links: tuple[_ExtractedLink, ...]


@dataclass(frozen=True, slots=True)
class _IndexedReport:
    sig: tuple[Any, ...]
    report_id: str
    workspace_id: str
    task_id: str | None
    created_at_iso: str
    created_ts: float
    text_folded: str | None
    text_bytes: int
    links: tuple[_ExtractedLink, ...]


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_branch_hint(cwd: str | None) -> str | None:
    if not cwd or "worktree" not in cwd.casefold():
        return None
    parts = [p for p in cwd.replace("\\", "/").split("/") if p]
    for idx, part in enumerate(parts):
        if "worktree" in part.casefold() and idx + 1 < len(parts):
            return "/".join(parts[idx + 1 :])
    return None


def _task_signature(task: WorkspaceTask) -> tuple[Any, ...]:
    progress_summary = task.latest_progress.summary if task.latest_progress else None
    return (
        task.workspace_id,
        task.title,
        task.goal,
        task.prompt,
        task.status,
        task.worktree_branch,
        task.worktree_path,
        task.cwd,
        task.remote_pushed_ref,
        progress_summary,
        task.review_completed_at,
        task.human_acceptance_requested_at,
        task.updated_at,
    )


def _report_signature(report: AgentReport) -> tuple[Any, ...]:
    return (
        report.workspace_id,
        report.task_id,
        report.created_at,
        report.message,
        report.message_zh,
        report.summary_zh,
        report.validation,
        tuple(report.artifact_refs),
    )


def _task_matches_sig(task: WorkspaceTask, sig: tuple[Any, ...]) -> bool:
    lp = task.latest_progress
    return bool(
        sig[0] == task.workspace_id
        and sig[1] == task.title
        and sig[2] == task.goal
        and sig[3] == task.prompt
        and sig[4] == task.status
        and sig[5] == task.worktree_branch
        and sig[6] == task.worktree_path
        and sig[7] == task.cwd
        and sig[8] == task.remote_pushed_ref
        and sig[9] == (lp.summary if lp is not None else None)
        and sig[10] == task.review_completed_at
        and sig[11] == task.human_acceptance_requested_at
        and sig[12] == task.updated_at
    )


def _report_matches_sig(report: AgentReport, sig: tuple[Any, ...]) -> bool:
    refs = report.artifact_refs
    cached_refs = sig[7]
    return bool(
        sig[0] == report.workspace_id
        and sig[1] == report.task_id
        and sig[2] == report.created_at
        and sig[3] == report.message
        and sig[4] == report.message_zh
        and sig[5] == report.summary_zh
        and sig[6] == report.validation
        and len(refs) == len(cached_refs)
        and (not refs or tuple(refs) == cached_refs)
    )


def _report_text_blobs(report: AgentReport) -> list[str | None]:
    return [
        report.message,
        report.message_zh,
        report.summary_zh,
        report.validation,
        *report.artifact_refs,
    ]


class _TaskReportSearchIndex:
    """Thread-safe, memory-bounded incremental index for tasks, reports, and pre-extracted links.

    Every ``sync`` compares O(1) field-tuple signatures against the live ``workspace_manager``
    snapshots, so additions, updates, in-place mutations, and deletions are reflected
    immediately with zero stale entries while eliminating repeated regex URL extraction and
    case-folding on hot keystrokes.
    """

    def __init__(self, max_text_bytes: int = _MAX_REPORT_TEXT_CACHE_BYTES) -> None:
        self._lock = threading.RLock()
        self._max_text_bytes = max_text_bytes
        self._tasks: dict[str, _IndexedTask] = {}
        self._reports: dict[str, _IndexedReport] = {}
        self._reports_by_task: dict[str, set[str]] = defaultdict(set)
        self._tasks_with_links: set[str] = set()
        self._reports_with_links: set[str] = set()
        self._report_text_lru: OrderedDict[str, int] = OrderedDict()
        self._cached_text_bytes = 0
        self._cached_snapshot: (
            tuple[
                dict[str, _IndexedTask],
                dict[str, _IndexedReport],
                dict[str, tuple[str, ...]],
                tuple[str, ...],
                tuple[str, ...],
            ]
            | None
        ) = None

    def clear(self) -> None:
        with self._lock:
            self._tasks.clear()
            self._reports.clear()
            self._reports_by_task.clear()
            self._tasks_with_links.clear()
            self._reports_with_links.clear()
            self._report_text_lru.clear()
            self._cached_text_bytes = 0
            self._cached_snapshot = None

    def _drop_report_text(self, report_id: str) -> None:
        prev_bytes = self._report_text_lru.pop(report_id, None)
        if prev_bytes is not None:
            self._cached_text_bytes -= prev_bytes

    def _evict_report_text_to_budget(self) -> None:
        while self._cached_text_bytes > self._max_text_bytes and self._report_text_lru:
            oldest_rid, oldest_bytes = self._report_text_lru.popitem(last=False)
            self._cached_text_bytes -= oldest_bytes
            entry = self._reports.get(oldest_rid)
            if entry is not None:
                # Replace with a new frozen record so already-published snapshots remain immutable.
                self._reports[oldest_rid] = replace(entry, text_folded=None, text_bytes=0)

    def _index_task(self, task: WorkspaceTask, sig: tuple[Any, ...], now_ts: float) -> _IndexedTask:
        progress_summary = task.latest_progress.summary if task.latest_progress else None
        branch = task.worktree_branch or _extract_branch_hint(task.worktree_path or task.cwd)
        is_pending_approval = task.status == WorkspaceTaskStatus.REVIEW and (
            task.review_completed_at is not None or task.human_acceptance_requested_at is not None
        )
        status_label = "pending_approval" if is_pending_approval else task.status.value
        updated_dt = _as_utc(task.updated_at)
        updated_ts = updated_dt.timestamp() if updated_dt is not None else now_ts
        title_branch_folded = f"{task.title or ''}\n{branch or ''}".casefold()
        own_fields = [
            task.id,
            task.title,
            task.goal,
            task.prompt,
            branch,
            task.worktree_path,
            task.cwd,
            task.remote_pushed_ref,
            progress_summary,
        ]
        fields_folded = "\n".join(str(val) for val in own_fields if val).casefold()
        snippet_fields = tuple(
            str(val) for val in (branch, progress_summary, task.goal, task.prompt) if val
        )
        links = _extract_links_from_blobs([task.title, task.goal, task.prompt, progress_summary])
        return _IndexedTask(
            sig=sig,
            task_id=task.id,
            workspace_id=task.workspace_id,
            title=task.title,
            branch=branch,
            cwd=task.worktree_path or task.cwd,
            status_label=status_label,
            is_pending_approval=is_pending_approval,
            updated_at_iso=task.updated_at.isoformat(),
            updated_ts=updated_ts,
            title_branch_folded=title_branch_folded,
            fields_folded=fields_folded,
            snippet_fields=snippet_fields,
            links=links,
        )

    def _index_report(
        self, report: AgentReport, sig: tuple[Any, ...], now_ts: float
    ) -> _IndexedReport:
        blobs = _report_text_blobs(report)
        joined = "\n".join(str(val) for val in blobs if val).casefold()
        text_bytes = len(joined.encode("utf-8")) if joined else 0
        created_dt = _as_utc(report.created_at)
        created_ts = created_dt.timestamp() if created_dt is not None else now_ts
        # Prioritize explicit deliverables and concise summaries before verbose bodies so
        # _MAX_LINKS_PER_RECORD never drops artifact_refs or summary_zh links.
        link_blobs: list[str | None] = [
            *report.artifact_refs,
            report.summary_zh,
            report.message_zh,
            report.message,
            report.validation,
        ]
        links = _extract_links_from_blobs(link_blobs)
        if text_bytes > self._max_text_bytes:
            # Oversized single report skips the folded-text cache; links remain indexed.
            text_folded: str | None = None
            stored_bytes = 0
        else:
            text_folded = joined
            stored_bytes = text_bytes
        return _IndexedReport(
            sig=sig,
            report_id=report.id,
            workspace_id=report.workspace_id,
            task_id=report.task_id,
            created_at_iso=report.created_at.isoformat(),
            created_ts=created_ts,
            text_folded=text_folded,
            text_bytes=stored_bytes,
            links=links,
        )

    def sync_and_snapshot(
        self,
        tasks_map: Mapping[str, WorkspaceTask],
        reports_map: Mapping[str, AgentReport],
        *,
        now_ts: float,
    ) -> tuple[
        dict[str, _IndexedTask],
        dict[str, _IndexedReport],
        dict[str, tuple[str, ...]],
        tuple[str, ...],
        tuple[str, ...],
    ]:
        with self._lock:
            mutated = False

            # Remove deleted tasks.
            if len(self._tasks) > len(tasks_map) or any(
                tid not in tasks_map for tid in self._tasks
            ):
                stale_task_ids = [tid for tid in self._tasks if tid not in tasks_map]
                for tid in stale_task_ids:
                    self._tasks.pop(tid, None)
                    self._tasks_with_links.discard(tid)
                    mutated = True

            # Upsert new/modified tasks (zero tuple allocation on unchanged entries).
            tasks_cache = self._tasks
            for tid, task in tasks_map.items():
                existing_task = tasks_cache.get(tid)
                if existing_task is not None and _task_matches_sig(task, existing_task.sig):
                    continue
                sig = _task_signature(task)
                indexed_task = self._index_task(task, sig, now_ts)
                tasks_cache[tid] = indexed_task
                if indexed_task.links:
                    self._tasks_with_links.add(tid)
                else:
                    self._tasks_with_links.discard(tid)
                mutated = True

            # Remove deleted reports.
            if len(self._reports) > len(reports_map) or any(
                rid not in reports_map for rid in self._reports
            ):
                stale_report_ids = [rid for rid in self._reports if rid not in reports_map]
                for rid in stale_report_ids:
                    old_rep = self._reports.pop(rid, None)
                    self._drop_report_text(rid)
                    self._reports_with_links.discard(rid)
                    if old_rep is not None and old_rep.task_id:
                        bucket = self._reports_by_task.get(old_rep.task_id)
                        if bucket is not None:
                            bucket.discard(rid)
                            if not bucket:
                                self._reports_by_task.pop(old_rep.task_id, None)
                    mutated = True

            # Upsert new/modified reports (zero tuple allocation on unchanged entries).
            reports_cache = self._reports
            for rid, report in reports_map.items():
                existing_rep = reports_cache.get(rid)
                if existing_rep is not None and _report_matches_sig(report, existing_rep.sig):
                    continue
                if existing_rep is not None:
                    self._drop_report_text(rid)
                    if existing_rep.task_id and existing_rep.task_id != report.task_id:
                        old_bucket = self._reports_by_task.get(existing_rep.task_id)
                        if old_bucket is not None:
                            old_bucket.discard(rid)
                            if not old_bucket:
                                self._reports_by_task.pop(existing_rep.task_id, None)
                sig = _report_signature(report)
                indexed_rep = self._index_report(report, sig, now_ts)
                reports_cache[rid] = indexed_rep
                if indexed_rep.text_folded is not None and indexed_rep.text_bytes > 0:
                    self._report_text_lru[rid] = indexed_rep.text_bytes
                    self._report_text_lru.move_to_end(rid)
                    self._cached_text_bytes += indexed_rep.text_bytes
                    if self._cached_text_bytes > self._max_text_bytes:
                        self._evict_report_text_to_budget()
                if indexed_rep.task_id:
                    self._reports_by_task[indexed_rep.task_id].add(rid)
                if indexed_rep.links:
                    self._reports_with_links.add(rid)
                else:
                    self._reports_with_links.discard(rid)
                mutated = True

            if mutated or self._cached_snapshot is None:
                self._evict_report_text_to_budget()
                self._cached_snapshot = (
                    dict(self._tasks),
                    dict(self._reports),
                    {tid: tuple(rids) for tid, rids in self._reports_by_task.items()},
                    tuple(self._tasks_with_links),
                    tuple(self._reports_with_links),
                )
            return self._cached_snapshot


_SEARCH_INDEX = _TaskReportSearchIndex()


def clear_search_index() -> None:
    """Clear the in-memory task/report/link search index (primarily for tests)."""
    _SEARCH_INDEX.clear()


def _bounded_stream_content_search(
    query: str,
    tab_stream_paths: Mapping[str, Path],
    *,
    already_matched_tab_ids: set[str],
    limit: int,
    budget_seconds: float = 0.12,
) -> dict[str, str]:
    """Bounded recent-message scan over targeted streams in storage.sqlite3 (no full table scan)."""
    if not tab_stream_paths or limit <= 0:
        return {}
    pending = [
        (tab_id, path)
        for tab_id, path in tab_stream_paths.items()
        if tab_id not in already_matched_tab_ids
    ]
    if not pending:
        return {}

    grouped: dict[Path, list[tuple[str, Path, str]]] = {}
    parent_locations: dict[Path, tuple[Path, str]] = {}
    for tab_id, path in pending:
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
        grouped.setdefault(db_file, []).append((tab_id, path, logical_name))

    deadline = time.monotonic() + budget_seconds
    hits: dict[str, str] = {}
    for db_file, entries in grouped.items():
        if len(hits) >= limit or time.monotonic() >= deadline:
            break
        if not db_file.exists():
            continue
        try:
            with connection(entries[0][1]) as db:
                db.execute("BEGIN")
                # Fetch targeted streams in small recency-ordered batches so we never scan the
                # entire streams table or load unused zstd/zlib dictionaries into memory.
                for offset in range(0, len(entries), _STREAM_LOOKUP_BATCH_SIZE):
                    if len(hits) >= limit or time.monotonic() >= deadline:
                        break
                    chunk = entries[offset : offset + _STREAM_LOOKUP_BATCH_SIZE]
                    logical_names = [logical_name for _, _, logical_name in chunk]
                    placeholders = ",".join("?" for _ in logical_names)
                    by_name: dict[str, tuple[int, bytes]] = {
                        str(name): (int(stream_id), bytes(dictionary))
                        for name, stream_id, dictionary in db.execute(
                            f"SELECT name, id, dictionary FROM streams WHERE name IN ({placeholders})",
                            logical_names,
                        )
                    }
                    for tab_id, _, logical_name in chunk:
                        if len(hits) >= limit or time.monotonic() >= deadline:
                            break
                        meta = by_name.get(logical_name)
                        if meta is None:
                            continue
                        stream_id, dictionary = meta
                        rows = db.execute(
                            "SELECT body FROM stream_events "
                            "WHERE name=? AND visible=1 AND kind IN ('turn_started','text_delta','turn_completed') "
                            "ORDER BY sequence DESC LIMIT 32",
                            (stream_id,),
                        ).fetchall()
                        for (body,) in rows:
                            try:
                                event = unpack(body, dictionary)
                            except OSError:
                                continue
                            if not isinstance(event, dict):
                                continue
                            payload = event.get("payload")
                            if not isinstance(payload, dict):
                                continue
                            candidate_text = (
                                payload.get("summary")
                                or payload.get("text")
                                or payload.get("final_text")
                                or payload.get("assistant_text")
                                or ""
                            )
                            if not isinstance(candidate_text, str) or not candidate_text:
                                continue
                            if query in candidate_text.casefold():
                                hits[tab_id] = _make_snippet([candidate_text], query)
                                break
        except OSError:
            continue
    return hits


def _tab_status_tier(
    tab: _TabRecord,
    *,
    pinned_ids: set[str],
    last_activity_at: datetime | None,
    cutoff: datetime | None,
) -> Literal["active", "dormant", "archived"]:
    if tab.archived:
        return "archived"
    if tab.id in pinned_ids:
        return "active"
    if cutoff is None:
        return "active"
    timestamps = [
        _as_utc(last_activity_at),
        _as_utc(tab.last_viewed_at),
        _as_utc(tab.created_at),
    ]
    valid = [ts for ts in timestamps if ts is not None]
    latest = max(valid) if valid else None
    if latest is not None and latest >= cutoff:
        return "active"
    return "dormant"


def _collect_tab_records(*, include_archived: bool) -> list[_TabRecord]:
    """Snapshot lightweight tab metadata directly from ``ttyd_manager.processes``."""
    records: list[_TabRecord] = []
    for proc in list(ttyd_manager.processes.values()):
        if proc.subagent_id or proc.parent_tab_id:
            continue
        if proc.archived and not include_archived:
            continue
        role = proc.workspace_role
        records.append(
            _TabRecord(
                id=proc.tab_id,
                name=proc.name or "",
                cwd=proc.cwd,
                archived=bool(proc.archived),
                archived_at=proc.archived_at,
                created_at=proc.created_at,
                last_viewed_at=proc.last_viewed_at,
                workspace_id=proc.workspace_id,
                workspace_name=proc.workspace_name,
                workspace_role=role.value if role is not None else None,
                managed_session_id=proc.managed_session_id,
            )
        )
    return records


def _tab_stream_path(state_root: Path, tab: _TabRecord) -> Path:
    ws_ns, sess_ns = tab_stream_identity(tab.id, tab.workspace_id, tab.managed_session_id)
    return state_root / ws_ns / "agent_streams" / f"{sess_ns}.jsonl"


def _unbound_cwds(tabs: Iterable[_TabRecord]) -> list[str]:
    return list(
        dict.fromkeys(
            cwd
            for tab in tabs
            if not tab.workspace_id
            and tab.workspace_role is None
            and not tab.managed_session_id
            and (cwd := (tab.cwd or "").strip())
        )
    )


def _search_snapshot(
    *,
    term: str,
    scope: Scope,
    workspace_id: str | None,
    include_archived: bool,
    hot_hours: float,
    limit: int,
    workspaces: dict[str, Workspace],
    tabs: list[_TabRecord],
    tasks_map: dict[str, WorkspaceTask],
    reports_map: dict[str, AgentReport],
    pinned_ids: set[str] | None,
    state_root: Path,
) -> list[dict[str, Any]]:
    query = term.casefold()
    tokens = tuple(tok for tok in query.split() if tok)
    now = datetime.now(timezone.utc)
    now_ts = now.timestamp()
    cutoff = now - timedelta(hours=hot_hours) if hot_hours > 0 else None
    resolved_pinned_ids = (
        pinned_ids
        if pinned_ids is not None
        else (
            chat_sidebar_preferences.get_store().get_all_pinned()
            if scope in ("all", "chats")
            else set()
        )
    )

    chat_hits: list[tuple[tuple[int, int, float], dict[str, Any]]] = []
    task_hits: list[tuple[tuple[int, float], dict[str, Any]]] = []
    aggregated_links: dict[str, _AggregatedLink] = {}

    # ---- Tasks & Task Reports (incremental pre-indexed cache) ----
    if scope in ("all", "tasks", "links"):
        (
            indexed_tasks,
            indexed_reports,
            reports_by_task,
            tasks_with_links,
            reports_with_links,
        ) = _SEARCH_INDEX.sync_and_snapshot(tasks_map, reports_map, now_ts=now_ts)

        def _task_allowed(task_entry: _IndexedTask) -> bool:
            if task_entry.workspace_id not in workspaces:
                return False
            if workspace_id and task_entry.workspace_id != workspace_id:
                return False
            raw_task = tasks_map.get(task_entry.task_id)
            if (
                raw_task is not None
                and raw_task.system_internal
                and raw_task.internal_kind == "feedback_reaper"
            ):
                return False
            return True

        if scope == "links":
            # Fast path for MR · 评测 tab: only inspect tasks and reports that actually have links.
            for tid in tasks_with_links:
                task_entry = indexed_tasks.get(tid)
                if task_entry is None or not _task_allowed(task_entry):
                    continue
                ws = workspaces.get(task_entry.workspace_id)
                ws_name = ws.name if ws is not None else None
                for link in task_entry.links:
                    _record_link_candidate(
                        aggregated_links,
                        link,
                        query=query,
                        tokens=tokens,
                        ws_id=task_entry.workspace_id,
                        ws_name=ws_name,
                        source_kind="task",
                        source_id=task_entry.task_id,
                        source_title=task_entry.title,
                        parent_title_branch_folded=task_entry.title_branch_folded,
                        fallback_branch=task_entry.branch,
                        updated_at_iso=task_entry.updated_at_iso,
                        updated_ts=task_entry.updated_ts,
                    )

            for rid in reports_with_links:
                rep_entry = indexed_reports.get(rid)
                if rep_entry is None or not rep_entry.task_id:
                    continue
                task_entry = indexed_tasks.get(rep_entry.task_id)
                if task_entry is None or not _task_allowed(task_entry):
                    continue
                ws = workspaces.get(task_entry.workspace_id)
                ws_name = ws.name if ws is not None else None
                rep_ts = max(task_entry.updated_ts, rep_entry.created_ts)
                rep_iso = (
                    rep_entry.created_at_iso
                    if rep_entry.created_ts > task_entry.updated_ts
                    else task_entry.updated_at_iso
                )
                for link in rep_entry.links:
                    _record_link_candidate(
                        aggregated_links,
                        link,
                        query=query,
                        tokens=tokens,
                        ws_id=task_entry.workspace_id,
                        ws_name=ws_name,
                        source_kind="task",
                        source_id=task_entry.task_id,
                        source_title=task_entry.title,
                        parent_title_branch_folded=task_entry.title_branch_folded,
                        fallback_branch=task_entry.branch,
                        updated_at_iso=rep_iso,
                        updated_ts=rep_ts,
                    )
        else:
            for tid, task_entry in indexed_tasks.items():
                if not _task_allowed(task_entry):
                    continue
                ws = workspaces.get(task_entry.workspace_id)
                ws_name = ws.name if ws is not None else None
                rep_ids = reports_by_task.get(tid, ())

                title_hit = query in task_entry.title_branch_folded
                field_hit = title_hit or (query in task_entry.fields_folded)
                matched_rep_ids: list[str] = []
                if not field_hit:
                    for rid in rep_ids:
                        rep_entry = indexed_reports.get(rid)
                        if rep_entry is None:
                            continue
                        rep_folded = rep_entry.text_folded
                        if rep_folded is None:
                            raw_rep = reports_map.get(rid)
                            if raw_rep is not None:
                                rep_folded = "\n".join(
                                    str(v) for v in _report_text_blobs(raw_rep) if v
                                ).casefold()
                        if rep_folded and query in rep_folded:
                            field_hit = True
                            matched_rep_ids.append(rid)
                            break

                matched_urls: list[str] = []
                seen_task_urls: set[str] = set()
                collect_link_hits = scope != "tasks"
                for link in task_entry.links:
                    if collect_link_hits:
                        cls = _record_link_candidate(
                            aggregated_links,
                            link,
                            query=query,
                            tokens=tokens,
                            ws_id=task_entry.workspace_id,
                            ws_name=ws_name,
                            source_kind="task",
                            source_id=tid,
                            source_title=task_entry.title,
                            parent_title_branch_folded=task_entry.title_branch_folded,
                            fallback_branch=task_entry.branch,
                            updated_at_iso=task_entry.updated_at_iso,
                            updated_ts=task_entry.updated_ts,
                        )
                    else:
                        cls = _classify_link_match(
                            link,
                            query=query,
                            tokens=tokens,
                            parent_title_branch_folded=task_entry.title_branch_folded,
                            mr_snap=_peek_mr_snapshot(link),
                        )
                    if cls is not None and link.url not in seen_task_urls:
                        seen_task_urls.add(link.url)
                        matched_urls.append(link.url)
                for rid in rep_ids:
                    rep_entry = indexed_reports.get(rid)
                    if rep_entry is None or not rep_entry.links:
                        continue
                    rep_ts = max(task_entry.updated_ts, rep_entry.created_ts)
                    rep_iso = (
                        rep_entry.created_at_iso
                        if rep_entry.created_ts > task_entry.updated_ts
                        else task_entry.updated_at_iso
                    )
                    for link in rep_entry.links:
                        if collect_link_hits:
                            cls = _record_link_candidate(
                                aggregated_links,
                                link,
                                query=query,
                                tokens=tokens,
                                ws_id=task_entry.workspace_id,
                                ws_name=ws_name,
                                source_kind="task",
                                source_id=tid,
                                source_title=task_entry.title,
                                parent_title_branch_folded=task_entry.title_branch_folded,
                                fallback_branch=task_entry.branch,
                                updated_at_iso=rep_iso,
                                updated_ts=rep_ts,
                            )
                        else:
                            cls = _classify_link_match(
                                link,
                                query=query,
                                tokens=tokens,
                                parent_title_branch_folded=task_entry.title_branch_folded,
                                mr_snap=_peek_mr_snapshot(link),
                            )
                        if cls is not None and link.url not in seen_task_urls:
                            seen_task_urls.add(link.url)
                            matched_urls.append(link.url)

                if not (field_hit or matched_urls):
                    continue

                snippet_sources: list[str | None] = list(task_entry.snippet_fields)
                if matched_rep_ids:
                    for rid in matched_rep_ids[:3]:
                        raw_rep = reports_map.get(rid)
                        if raw_rep is not None:
                            snippet_sources.extend(_report_text_blobs(raw_rep))
                elif not (
                    any(query in s.casefold() for s in task_entry.snippet_fields)
                    and task_entry.snippet_fields
                ):
                    for rid in rep_ids[:4]:
                        raw_rep = reports_map.get(rid)
                        if raw_rep is not None:
                            snippet_sources.extend(_report_text_blobs(raw_rep))

                snippet = _make_snippet(snippet_sources, query)
                priority = 0 if task_entry.is_pending_approval else (1 if title_hit else 2)
                task_hits.append(
                    (
                        (priority, -task_entry.updated_ts),
                        {
                            "kind": "task",
                            "id": tid,
                            "title": task_entry.title,
                            "workspace_id": task_entry.workspace_id,
                            "workspace_name": ws_name,
                            "status": task_entry.status_label,
                            "branch": task_entry.branch,
                            "cwd": task_entry.cwd,
                            "snippet": snippet,
                            "urls": matched_urls[:3],
                            "updated_at": task_entry.updated_at_iso,
                        },
                    )
                )

    # ---- Chats (Active Hot, Dormant, Archived) with lazy display workspace resolution ----
    if scope in ("all", "chats", "links") and tabs:
        active_first_tabs = sorted(
            tabs,
            key=lambda t: (
                1 if t.archived else 0,
                -((_as_utc(t.last_viewed_at or t.created_at) or now).timestamp()),
            ),
        )
        ws_fingerprint = _workspaces_cache_fingerprint(workspaces)
        ws_name_matched_ids = {
            ws_id
            for ws_id, ws in workspaces.items()
            if (not workspace_id or ws_id == workspace_id) and query in ws.name.casefold()
        }

        resolved_display_ws: dict[str, tuple[str, str] | None] = {}
        active_tabs = [t for t in active_first_tabs if not t.archived]

        if ws_name_matched_ids:
            # Query matches a workspace name: resolve active cwds first, then newest-first archived cwds.
            active_cwds = _unbound_cwds(active_tabs)
            if active_cwds:
                resolved_display_ws.update(
                    _resolve_display_workspaces_sync(active_cwds, ws_fingerprint)
                )
            active_cwd_set = set(active_cwds)
            archived_cwds = [
                cwd
                for cwd in _unbound_cwds(t for t in active_first_tabs if t.archived)
                if cwd not in active_cwd_set
            ]
            if archived_cwds:
                resolved_display_ws.update(
                    _resolve_display_workspaces_sync(
                        archived_cwds,
                        ws_fingerprint,
                        probe_budget_seconds=0.06,
                    )
                )
        elif workspace_id:
            # Pre-resolve only active unbound tabs (small set) so stream reads respect workspace_id.
            active_cwds = _unbound_cwds(active_tabs)
            if active_cwds:
                resolved_display_ws.update(
                    _resolve_display_workspaces_sync(active_cwds, ws_fingerprint)
                )

        def _tab_ws_info(tab: _TabRecord) -> tuple[str | None, str | None]:
            if tab.workspace_id:
                ws_name = tab.workspace_name or (
                    workspaces[tab.workspace_id].name if tab.workspace_id in workspaces else None
                )
                return tab.workspace_id, ws_name
            cwd = (tab.cwd or "").strip()
            if cwd and tab.workspace_role is None and not tab.managed_session_id:
                disp = resolved_display_ws.get(cwd)
                if disp is not None:
                    return disp[0], disp[1]
            return None, tab.workspace_name

        # Read cached stream summaries for all active tabs + up to 200 newest archived tabs
        # (only when archived tabs are included). When workspace_id is set, prioritize bound
        # archived tabs of workspace_id and verify unbound archived tabs before consuming budget
        # so out-of-workspace archived tabs never starve the target workspace.
        summary_targets: dict[str, Path] = {}
        stream_paths_for_scan: dict[str, Path] = {}
        for tab in active_tabs:
            if workspace_id:
                tab_ws_id, _ = _tab_ws_info(tab)
                if tab_ws_id != workspace_id:
                    continue
            path = _tab_stream_path(state_root, tab)
            summary_targets[tab.id] = path
            stream_paths_for_scan[tab.id] = path

        if include_archived:
            archived_tabs = [t for t in active_first_tabs if t.archived]
            archived_summary_budget = 200
            if workspace_id:
                # 1) Bound archived tabs of workspace_id first (guaranteed budget share).
                for tab in archived_tabs:
                    if archived_summary_budget <= 0:
                        break
                    if tab.workspace_id == workspace_id:
                        summary_targets[tab.id] = _tab_stream_path(state_root, tab)
                        archived_summary_budget -= 1
                # 2) Unbound archived tabs matching workspace_id (bounded display-ws probe).
                if archived_summary_budget > 0:
                    unbound_archived = [
                        tab
                        for tab in archived_tabs
                        if not tab.workspace_id
                        and tab.workspace_role is None
                        and not tab.managed_session_id
                    ]
                    missing_arch_cwds = [
                        cwd
                        for cwd in _unbound_cwds(unbound_archived)
                        if cwd not in resolved_display_ws
                    ]
                    if missing_arch_cwds:
                        resolved_display_ws.update(
                            _resolve_display_workspaces_sync(
                                missing_arch_cwds,
                                ws_fingerprint,
                                probe_budget_seconds=0.04,
                            )
                        )
                    for tab in unbound_archived:
                        if archived_summary_budget <= 0:
                            break
                        tab_ws_id, _ = _tab_ws_info(tab)
                        if tab_ws_id == workspace_id:
                            summary_targets[tab.id] = _tab_stream_path(state_root, tab)
                            archived_summary_budget -= 1
            else:
                for tab in archived_tabs[:archived_summary_budget]:
                    summary_targets[tab.id] = _tab_stream_path(state_root, tab)

        summaries: dict[str, StreamSummary | None] = (
            read_stream_summaries_batch_sync(summary_targets) if summary_targets else {}
        )
        matched_tab_ids: set[str] = set()
        pending_chat_candidates: list[tuple[_TabRecord, str, bool, list[str]]] = []
        pending_chat_link_sources: list[
            tuple[_TabRecord, list[_ExtractedLink], str, float, str]
        ] = []

        links_only = scope == "links"
        for tab in active_first_tabs:
            if workspace_id:
                if tab.workspace_id and tab.workspace_id != workspace_id:
                    continue
                if not tab.archived and not tab.workspace_id:
                    disp_ws_id, _ = _tab_ws_info(tab)
                    if disp_ws_id != workspace_id:
                        continue
            summary = summaries.get(tab.id)
            excerpt_text = summary.excerpt.text if summary and summary.excerpt else None
            summary_urls = summary.assistant_mr_urls if summary else ()
            tab_name = tab.name
            has_any_link_hint = (
                bool(summary_urls)
                or ("http" in tab_name.casefold())
                or (excerpt_text is not None and "http" in excerpt_text.casefold())
            )
            if links_only and not has_any_link_hint:
                continue

            branch = _extract_branch_hint(tab.cwd)
            title_branch_folded = (
                f"{tab_name}\n{branch}".casefold() if branch else tab_name.casefold()
            )

            qualifying_tab_links: list[_ExtractedLink] = []
            if has_any_link_hint:
                tab_links = _extract_links_from_blobs([tab_name, excerpt_text, *summary_urls])
                for link in tab_links:
                    mr_snap = _peek_mr_snapshot(link)
                    if (
                        _classify_link_match(
                            link,
                            query=query,
                            tokens=tokens,
                            parent_title_branch_folded=title_branch_folded,
                            mr_snap=mr_snap,
                        )
                        is not None
                    ):
                        qualifying_tab_links.append(link)

                if qualifying_tab_links:
                    tab_dt = (
                        _as_utc(
                            (summary.last_activity_at if summary else None)
                            or tab.last_viewed_at
                            or tab.created_at
                        )
                        or now
                    )
                    pending_chat_link_sources.append(
                        (
                            tab,
                            qualifying_tab_links,
                            title_branch_folded,
                            tab_dt.timestamp(),
                            tab_dt.isoformat(),
                        )
                    )

            if links_only:
                continue

            title_hit = query in title_branch_folded
            field_hit = title_hit
            if not field_hit:
                if query in tab.id.casefold():
                    field_hit = True
                elif tab.cwd and query in tab.cwd.casefold():
                    field_hit = True
                elif excerpt_text and query in excerpt_text.casefold():
                    field_hit = True
                elif summary_urls and any(query in u.casefold() for u in summary_urls):
                    field_hit = True
                else:
                    _, ws_name = _tab_ws_info(tab)
                    if ws_name and query in ws_name.casefold():
                        field_hit = True

            if field_hit or qualifying_tab_links:
                matched_tab_ids.add(tab.id)
                snippet = _make_snippet([excerpt_text, branch, tab.cwd], query)
                pending_chat_candidates.append(
                    (tab, snippet, title_hit, [item.url for item in qualifying_tab_links[:3]])
                )

        # Resolve display workspaces and filter pending_chat_candidates by workspace_id BEFORE
        # deciding whether _bounded_stream_content_search is needed, so out-of-workspace archived
        # hits can never starve active stream-body search.
        if workspace_id and pending_chat_candidates:
            cand_missing_cwds = [
                cwd
                for cwd in _unbound_cwds(cand[0] for cand in pending_chat_candidates)
                if cwd not in resolved_display_ws
            ]
            if cand_missing_cwds:
                resolved_display_ws.update(
                    _resolve_display_workspaces_sync(cand_missing_cwds, ws_fingerprint)
                )
            pending_chat_candidates = [
                cand for cand in pending_chat_candidates if _tab_ws_info(cand[0])[0] == workspace_id
            ]

        # Bounded stream body scan for active tabs when metadata hits alone didn't fill the limit.
        if scope in ("all", "chats") and len(pending_chat_candidates) < limit:
            content_hits = _bounded_stream_content_search(
                query,
                stream_paths_for_scan,
                already_matched_tab_ids=matched_tab_ids,
                limit=limit - len(pending_chat_candidates),
            )
            if content_hits:
                by_id = {t.id: t for t in active_tabs}
                for tab_id, snippet in content_hits.items():
                    matched_tab = by_id.get(tab_id)
                    if matched_tab is not None:
                        matched_tab_ids.add(tab_id)
                        pending_chat_candidates.append((matched_tab, snippet, False, []))

        # Lazy display-workspace resolution ONLY for matched chat & link-source tabs!
        matched_cwds = _unbound_cwds(
            [cand[0] for cand in pending_chat_candidates]
            + [src[0] for src in pending_chat_link_sources]
        )
        missing_cwds = [cwd for cwd in matched_cwds if cwd not in resolved_display_ws]
        if missing_cwds:
            resolved_display_ws.update(
                _resolve_display_workspaces_sync(missing_cwds, ws_fingerprint)
            )

        for tab, matched_links, title_branch_folded, tab_ts, tab_iso in pending_chat_link_sources:
            ws_id, ws_name = _tab_ws_info(tab)
            if workspace_id and ws_id != workspace_id:
                continue
            branch = _extract_branch_hint(tab.cwd)
            for link in matched_links:
                _record_link_candidate(
                    aggregated_links,
                    link,
                    query=query,
                    tokens=tokens,
                    ws_id=ws_id,
                    ws_name=ws_name,
                    source_kind="chat",
                    source_id=tab.id,
                    source_title=tab.name or "Untitled",
                    parent_title_branch_folded=title_branch_folded,
                    fallback_branch=branch,
                    updated_at_iso=tab_iso,
                    updated_ts=tab_ts,
                )

        for tab, snippet, title_hit, urls in pending_chat_candidates:
            ws_id, ws_name = _tab_ws_info(tab)
            if workspace_id and ws_id != workspace_id:
                continue
            summary = summaries.get(tab.id)
            tier = _tab_status_tier(
                tab,
                pinned_ids=resolved_pinned_ids,
                last_activity_at=summary.last_activity_at if summary is not None else None,
                cutoff=cutoff,
            )
            branch = _extract_branch_hint(tab.cwd)
            tier_rank = 0 if tier == "active" else (1 if tier == "dormant" else 2)
            chat_dt = (
                _as_utc(
                    (summary.last_activity_at if summary else None)
                    or tab.last_viewed_at
                    or tab.created_at
                )
                or now
            )
            ts = chat_dt.timestamp()
            chat_hits.append(
                (
                    (tier_rank, 0 if title_hit else 1, -ts),
                    {
                        "kind": "chat",
                        "id": tab.id,
                        "title": tab.name or "Untitled",
                        "workspace_id": ws_id,
                        "workspace_name": ws_name,
                        "status": tier,
                        "archived": tab.archived,
                        "is_managed": bool(tab.managed_session_id or tab.workspace_role),
                        "workspace_role": tab.workspace_role,
                        "branch": branch,
                        "cwd": tab.cwd,
                        "snippet": snippet,
                        "urls": urls[:3],
                        "updated_at": chat_dt.isoformat(),
                    },
                )
            )

    chat_hits.sort(key=lambda item: item[0])
    task_hits.sort(key=lambda item: item[0])

    ordered_chats = [row for _, row in chat_hits[:limit]]
    ordered_tasks = [row for _, row in task_hits[:limit]]
    ordered_links = (
        _finalize_link_hits(aggregated_links, limit=limit) if scope in ("all", "links") else []
    )

    if scope == "chats":
        return ordered_chats[:limit]
    if scope == "tasks":
        return ordered_tasks[:limit]
    if scope == "links":
        return ordered_links[:limit]

    # Balanced round-robin so matching chats, tasks, and MR/Arena links all surface together.
    rounds = zip_longest(ordered_chats, ordered_tasks, ordered_links)
    return list(islice((row for batch in rounds for row in batch if row is not None), limit))


@router.get("")
async def search(
    q: Annotated[str, Query(min_length=1, max_length=256)],
    workspace_id: Annotated[str | None, Query(max_length=256)] = None,
    scope: Scope = "all",
    include_archived: bool = True,
    hot_hours: Annotated[float, Query(ge=0.0, le=8760.0)] = 48.0,
    limit: Annotated[int, Query(ge=1, le=100)] = 40,
) -> dict[str, Any]:
    """Global Cmd+K search across active/dormant/archived chats, tasks, branches, and MR/Arena links."""
    started_at = time.perf_counter()
    term = q.strip()
    if not term or "\x00" in term:
        raise HTTPException(status_code=422, detail="Enter a search term")

    workspaces = dict(workspace_manager.workspaces)
    if workspace_id and workspace_id not in workspaces:
        raise HTTPException(status_code=404, detail="Workspace not found")

    tabs: list[_TabRecord] = []
    if scope in ("all", "chats", "links"):
        tabs = _collect_tab_records(include_archived=include_archived)

    tasks_map: dict[str, WorkspaceTask] = {}
    reports_map: dict[str, AgentReport] = {}
    if scope in ("all", "tasks", "links"):
        tasks_map = dict(workspace_manager.tasks)
        reports_map = dict(workspace_manager.reports)

    state_root = _state_root()
    results = await asyncio.to_thread(
        _search_snapshot,
        term=term,
        scope=scope,
        workspace_id=workspace_id,
        include_archived=include_archived,
        hot_hours=hot_hours,
        limit=limit,
        workspaces=workspaces,
        tabs=tabs,
        tasks_map=tasks_map,
        reports_map=reports_map,
        pinned_ids=None,
        state_root=state_root,
    )
    elapsed_ms = round((time.perf_counter() - started_at) * 1000.0, 2)
    return {
        "query": term,
        "total": len(results),
        "elapsed_ms": elapsed_ms,
        "results": results,
    }
