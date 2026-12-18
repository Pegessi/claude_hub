"""Lightweight global search over existing storage.sqlite3 (chats, tasks, branches, MR/Arena links)."""

from __future__ import annotations

import asyncio
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import islice, zip_longest
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from ..auth.dependencies import get_current_user
from ..models import AgentReport, TerminalTab, Workspace, WorkspaceTask, WorkspaceTaskStatus
from ..services import chat_sidebar_preferences, ttyd_manager, workspace_manager
from ..services.agent_stream.store import AgentStreamStore, read_stream_summaries_batch_sync
from ..services.local_storage import connection, storage_location, unpack
from ..services.terminal_runtime.manager.status import tab_stream_identity
from .tabs import _attach_display_workspaces, _is_subagent_tab

router = APIRouter(prefix="/api/search", tags=["search"], dependencies=[Depends(get_current_user)])
Scope = Literal["all", "chats", "tasks", "links"]

_MR_URL_RE = re.compile(
    r"https?://[^\s<>()\[\]\"']+/(?:merge_requests|pull)/\d+[^\s<>()\[\]\"']*",
    re.IGNORECASE,
)
_ARENA_URL_RE = re.compile(
    r"https?://[^\s<>()\[\]\"']*(?:arena|evals?|evaluation|insight)[^\s<>()\[\]\"']*",
    re.IGNORECASE,
)
_TRAILING_PUNCT = ".,;:!?)'\"`>"


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _clean_url(url: str) -> str:
    return url.rstrip(_TRAILING_PUNCT)


def _extract_urls(text: str) -> list[tuple[str, str]]:
    """Return deduplicated ``(link_kind, url)`` pairs for MR/PR and Arena/Eval links."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for match in _MR_URL_RE.finditer(text):
        cleaned = _clean_url(match.group(0))
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            found.append(("mr", cleaned))
    for match in _ARENA_URL_RE.finditer(text):
        cleaned = _clean_url(match.group(0))
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            found.append(("arena", cleaned))
    return found


def _extract_branch_hint(cwd: str | None) -> str | None:
    if not cwd:
        return None
    parts = [p for p in Path(cwd).parts if p not in ("/", "")]
    for idx, part in enumerate(parts):
        if "worktree" in part.lower() and idx + 1 < len(parts):
            return "/".join(parts[idx + 1 :])
    return None


def _make_snippet(fields: list[str | None], query: str, max_len: int = 160) -> str:
    for raw in fields:
        if not raw:
            continue
        text = " ".join(str(raw).split())
        idx = text.casefold().find(query)
        if idx == -1:
            continue
        start = max(0, idx - 48)
        end = min(len(text), idx + len(query) + 88)
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(text) else ""
        return f"{prefix}{text[start:end]}{suffix}"[:max_len]
    for raw in fields:
        if raw and str(raw).strip():
            text = " ".join(str(raw).split())
            return (text[: max_len - 1] + "…") if len(text) > max_len else text
    return ""


def _bounded_stream_content_search(
    query: str,
    tab_stream_names: dict[str, str],
    *,
    already_matched_tab_ids: set[str],
    limit: int,
    budget_seconds: float = 0.12,
) -> dict[str, str]:
    """Bounded recent-message scan directly over storage.sqlite3 (no sidecar DB)."""
    if not tab_stream_names or limit <= 0:
        return {}
    sample_store = AgentStreamStore("terminal-tabs", "terminal-tab-search-probe")
    database, _ = storage_location(sample_store.path)
    if not database.exists():
        return {}

    deadline = time.monotonic() + budget_seconds
    hits: dict[str, str] = {}
    try:
        with connection(sample_store.path) as db:
            by_name = {
                name: (stream_id, dictionary)
                for stream_id, name, dictionary in db.execute(
                    "SELECT id, name, dictionary FROM streams"
                )
            }
            for tab_id, stream_name in tab_stream_names.items():
                if tab_id in already_matched_tab_ids or len(hits) >= limit:
                    continue
                if time.monotonic() >= deadline:
                    break
                meta = by_name.get(stream_name)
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
        return hits
    return hits


def _tab_status_tier(
    tab: TerminalTab,
    *,
    pinned_ids: set[str],
    last_activity_at: datetime | None,
    cutoff: datetime | None,
) -> Literal["active", "dormant", "archived"]:
    if tab.archived:
        return "archived"
    if tab.id in pinned_ids or tab.is_unread:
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


def _search_snapshot(
    *,
    term: str,
    scope: Scope,
    workspace_id: str | None,
    include_archived: bool,
    hot_hours: float,
    limit: int,
    workspaces: dict[str, Workspace],
    tabs: list[TerminalTab],
    tasks: list[WorkspaceTask],
    reports: list[AgentReport],
    pinned_ids: set[str],
) -> list[dict[str, Any]]:
    query = term.casefold()
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=hot_hours) if hot_hours > 0 else None

    chat_hits: list[tuple[tuple[int, int, float], dict[str, Any]]] = []
    task_hits: list[tuple[tuple[int, float], dict[str, Any]]] = []
    link_hits: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    def _record_links(
        text_blobs: list[str | None],
        *,
        ws_id: str | None,
        ws_name: str | None,
        source_kind: str,
        source_id: str,
        source_title: str,
        force_include: bool,
    ) -> list[str]:
        matched_urls: list[str] = []
        for blob in text_blobs:
            if not blob:
                continue
            for link_kind, url in _extract_urls(blob):
                mr_short = "!" + url.rsplit("/", 1)[-1].split("#", 1)[0].split("?", 1)[0]
                direct_hit = query in url.casefold() or (
                    link_kind == "mr" and query == mr_short.casefold()
                )
                if direct_hit or force_include:
                    matched_urls.append(url)
                    if (
                        scope in ("all", "links")
                        and url not in seen_urls
                        and len(link_hits) < limit
                    ):
                        seen_urls.add(url)
                        link_hits.append(
                            {
                                "kind": "link",
                                "link_kind": link_kind,
                                "id": f"{source_kind}:{source_id}:{url}",
                                "title": url,
                                "url": url,
                                "workspace_id": ws_id,
                                "workspace_name": ws_name,
                                "status": "mr" if link_kind == "mr" else "arena",
                                "source_kind": source_kind,
                                "source_id": source_id,
                                "snippet": source_title,
                            }
                        )
        return matched_urls

    # ---- Tasks & Task Reports ----
    reports_by_task: dict[str, list[AgentReport]] = defaultdict(list)
    if scope in ("all", "tasks", "links"):
        for report in reports:
            if report.task_id and (not workspace_id or report.workspace_id == workspace_id):
                reports_by_task[report.task_id].append(report)

        for task in tasks:
            ws = workspaces.get(task.workspace_id)
            ws_name = ws.name if ws is not None else None
            task_reports = reports_by_task.get(task.id, [])
            report_texts: list[str | None] = []
            for rep in task_reports:
                report_texts.extend(
                    [
                        rep.message,
                        rep.message_zh,
                        rep.summary_zh,
                        rep.validation,
                        *rep.artifact_refs,
                    ]
                )
            progress_summary = task.latest_progress.summary if task.latest_progress else None
            branch = task.worktree_branch or _extract_branch_hint(task.worktree_path or task.cwd)
            search_fields: list[str | None] = [
                task.id,
                task.title,
                task.goal,
                task.prompt,
                branch,
                task.worktree_path,
                task.cwd,
                task.remote_pushed_ref,
                progress_summary,
                *report_texts,
            ]
            title_hit = query in (task.title or "").casefold() or query in (branch or "").casefold()
            field_hit = title_hit or any(
                query in str(val).casefold() for val in search_fields if val
            )
            urls = _record_links(
                [task.title, task.prompt, progress_summary, *report_texts],
                ws_id=task.workspace_id,
                ws_name=ws_name,
                source_kind="task",
                source_id=task.id,
                source_title=task.title,
                force_include=field_hit,
            )
            if not (field_hit or urls) or scope == "links":
                continue

            is_pending_approval = task.status == WorkspaceTaskStatus.REVIEW and (
                task.review_completed_at is not None
                or task.human_acceptance_requested_at is not None
            )
            status_label = "pending_approval" if is_pending_approval else task.status.value
            snippet = _make_snippet(
                [
                    branch,
                    progress_summary,
                    task.goal,
                    *report_texts,
                    task.prompt,
                ],
                query,
            )
            updated_ts = (_as_utc(task.updated_at) or now).timestamp()
            priority = 0 if is_pending_approval else (1 if title_hit else 2)
            task_hits.append(
                (
                    (priority, -updated_ts),
                    {
                        "kind": "task",
                        "id": task.id,
                        "title": task.title,
                        "workspace_id": task.workspace_id,
                        "workspace_name": ws_name,
                        "status": status_label,
                        "branch": branch,
                        "cwd": task.worktree_path or task.cwd,
                        "snippet": snippet,
                        "urls": urls[:3],
                        "updated_at": task.updated_at.isoformat(),
                    },
                )
            )

    # ---- Chats (Active Hot, Dormant, Archived) ----
    if scope in ("all", "chats", "links"):
        active_first_tabs = sorted(
            tabs,
            key=lambda t: (
                1 if t.archived else 0,
                -((_as_utc(t.last_viewed_at or t.created_at) or now).timestamp()),
            ),
        )
        # Read cached stream summaries for all active tabs + up to 200 newest archived tabs
        # so search stays fast even when 3,000+ archived tabs exist.
        summary_targets: dict[str, Path] = {}
        stream_names_for_scan: dict[str, str] = {}
        archived_summary_budget = 200
        for tab in active_first_tabs:
            ws_ns, sess_ns = tab_stream_identity(tab.id, tab.workspace_id, tab.managed_session_id)
            store = AgentStreamStore(ws_ns, sess_ns)
            if not tab.archived:
                summary_targets[tab.id] = store.path
                _, stream_name = storage_location(store.path)
                stream_names_for_scan[tab.id] = stream_name
            elif archived_summary_budget > 0:
                summary_targets[tab.id] = store.path
                archived_summary_budget -= 1

        summaries = read_stream_summaries_batch_sync(summary_targets)
        matched_tab_ids: set[str] = set()

        def _append_chat_hit(
            tab: TerminalTab,
            *,
            snippet: str,
            title_hit: bool,
            urls: list[str],
        ) -> None:
            matched_tab_ids.add(tab.id)
            ws_id = tab.workspace_id or tab.display_workspace_id
            ws_name = (
                tab.workspace_name
                or tab.display_workspace_name
                or (workspaces[ws_id].name if ws_id and ws_id in workspaces else None)
            )
            summary = summaries.get(tab.id)
            tier = _tab_status_tier(
                tab,
                pinned_ids=pinned_ids,
                last_activity_at=summary.last_activity_at if summary is not None else None,
                cutoff=cutoff,
            )
            branch = _extract_branch_hint(tab.cwd)
            tier_rank = 0 if tier == "active" else (1 if tier == "dormant" else 2)
            ts = (
                _as_utc(
                    (summary.last_activity_at if summary else None)
                    or tab.last_viewed_at
                    or tab.created_at
                )
                or now
            ).timestamp()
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
                        "archived": bool(tab.archived),
                        "is_managed": bool(tab.managed_session_id or tab.workspace_role),
                        "workspace_role": tab.workspace_role.value if tab.workspace_role else None,
                        "branch": branch,
                        "cwd": tab.cwd,
                        "snippet": snippet,
                        "urls": urls[:3],
                    },
                )
            )

        for tab in active_first_tabs:
            if tab.archived and not include_archived:
                continue
            ws_id = tab.workspace_id or tab.display_workspace_id
            ws_name = (
                tab.workspace_name
                or tab.display_workspace_name
                or (workspaces[ws_id].name if ws_id and ws_id in workspaces else None)
            )
            branch = _extract_branch_hint(tab.cwd)
            summary = summaries.get(tab.id)
            excerpt_text = summary.excerpt.text if summary and summary.excerpt else None
            summary_urls = list(summary.assistant_mr_urls) if summary else []

            title_hit = query in (tab.name or "").casefold() or query in (branch or "").casefold()
            tab_search_fields: list[str | None] = [
                tab.id,
                tab.name,
                tab.cwd,
                branch,
                ws_name,
                excerpt_text,
                *summary_urls,
            ]
            field_hit = title_hit or any(
                query in str(val).casefold() for val in tab_search_fields if val
            )
            urls = _record_links(
                [tab.name, excerpt_text, *summary_urls],
                ws_id=ws_id,
                ws_name=ws_name,
                source_kind="chat",
                source_id=tab.id,
                source_title=tab.name or "Untitled",
                force_include=field_hit,
            )
            if (field_hit or urls) and scope != "links":
                snippet = _make_snippet([excerpt_text, branch, tab.cwd], query)
                _append_chat_hit(tab, snippet=snippet, title_hit=title_hit, urls=urls)

        # Bounded stream body scan for active tabs when metadata hits alone didn't fill the limit.
        if scope in ("all", "chats") and len(chat_hits) < limit:
            content_hits = _bounded_stream_content_search(
                query,
                stream_names_for_scan,
                already_matched_tab_ids=matched_tab_ids,
                limit=limit - len(chat_hits),
            )
            by_id = {t.id: t for t in active_first_tabs}
            for tab_id, snippet in content_hits.items():
                matched_tab = by_id.get(tab_id)
                if matched_tab is not None:
                    _append_chat_hit(matched_tab, snippet=snippet, title_hit=False, urls=[])

    chat_hits.sort(key=lambda item: item[0])
    task_hits.sort(key=lambda item: item[0])

    ordered_chats = [row for _, row in chat_hits[:limit]]
    ordered_tasks = [row for _, row in task_hits[:limit]]
    ordered_links = link_hits[:limit]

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
    term = q.strip()
    if not term or "\x00" in term:
        raise HTTPException(status_code=422, detail="Enter a search term")

    workspaces = dict(workspace_manager.workspaces)
    if workspace_id and workspace_id not in workspaces:
        raise HTTPException(status_code=404, detail="Workspace not found")

    tabs: list[TerminalTab] = []
    if scope in ("all", "chats", "links"):
        tabs = ttyd_manager.list_tabs()
        if include_archived:
            tabs.extend(ttyd_manager.list_archived_tabs())
        tabs = [t for t in tabs if not _is_subagent_tab(t)]
        await _attach_display_workspaces(tabs)
        if workspace_id:
            tabs = [t for t in tabs if (t.workspace_id or t.display_workspace_id) == workspace_id]

    tasks: list[WorkspaceTask] = []
    reports: list[AgentReport] = []
    if scope in ("all", "tasks", "links"):
        tasks = [
            t
            for t in workspace_manager.tasks.values()
            if t.workspace_id in workspaces
            and (not workspace_id or t.workspace_id == workspace_id)
            and not (t.system_internal and t.internal_kind == "feedback_reaper")
        ]
        reports = list(workspace_manager.reports.values())

    pinned_ids = await asyncio.to_thread(chat_sidebar_preferences.get_store().get_all_pinned)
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
        tasks=tasks,
        reports=reports,
        pinned_ids=pinned_ids,
    )
    return {
        "query": term,
        "total": len(results),
        "results": results,
    }
