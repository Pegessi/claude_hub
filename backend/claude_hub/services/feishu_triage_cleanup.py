"""Auto-archive idle Feishu ``/ai`` and realtime triage tabs without losing history."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from ..models import AgentRuntimeStatus, ManagedSessionStatus, TerminalTab
from .agent_stream.store import AgentStreamStore, read_stream_summaries_batch_sync
from .chat_sidebar_preferences import get_store as get_chat_sidebar_preferences_store
from .local_storage import document_exists, read_document
from .runtime_isolation import resolve_runtime_home
from .terminal_runtime.manager.status import tab_stream_identity
from .ttyd_manager import ttyd_manager

logger = logging.getLogger(__name__)

DEFAULT_FEISHU_TRIAGE_IDLE_HOURS = 2.0
_FEISHU_TRIAGE_NAME_PREFIXES = (
    "feishu /ai",
    "feishu realtime triage:",
    "飞书 /ai",
)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def collect_feishu_triage_tab_ids() -> set[str]:
    """Read tab IDs registered by ``feishu_ai_command`` channel mappings (read-only)."""
    state_path = resolve_runtime_home() / "feishu_ai_command.json"
    if not document_exists(state_path):
        return set()
    try:
        data = read_document(state_path)
    except Exception:
        return set()
    if not isinstance(data, Mapping):
        return set()
    channel_tabs = data.get("channel_tabs")
    if not isinstance(channel_tabs, Mapping):
        return set()
    found: set[str] = set()
    for entry in channel_tabs.values():
        if isinstance(entry, str) and entry.strip():
            found.add(entry.strip())
        elif isinstance(entry, Mapping):
            tab_id = str(entry.get("tab_id") or "").strip()
            if tab_id:
                found.add(tab_id)
    return found


def is_feishu_triage_tab(tab: TerminalTab, feishu_tab_ids: set[str]) -> bool:
    """True when ``tab`` is an auto-created Feishu ``/ai`` or realtime triage window."""
    if tab.id in feishu_tab_ids:
        return True
    name = (tab.name or "").strip().lower()
    return any(name.startswith(prefix) for prefix in _FEISHU_TRIAGE_NAME_PREFIXES)


async def _tab_has_unfinished_turn(store: AgentStreamStore) -> bool:
    try:
        return (await store.latest_unfinished_turn()) is not None
    except Exception:
        return False


async def sweep_idle_feishu_triage_tabs(
    *,
    now: datetime | None = None,
    idle_hours: float = DEFAULT_FEISHU_TRIAGE_IDLE_HOURS,
    dry_run: bool = False,
    manager: Any = None,
) -> dict[str, Any]:
    """Archive completed Feishu ``/ai`` / triage tabs idle longer than ``idle_hours`` unless pinned."""
    moment = _as_utc(now) or datetime.now(timezone.utc)
    cutoff = moment - timedelta(hours=max(0.0, float(idle_hours)))

    active_tabs = ttyd_manager.list_tabs()
    feishu_tab_ids = await asyncio.to_thread(collect_feishu_triage_tab_ids)
    candidates = [
        tab
        for tab in active_tabs
        if not tab.archived
        and not (tab.subagent_id or tab.parent_tab_id)
        and is_feishu_triage_tab(tab, feishu_tab_ids)
    ]
    if not candidates:
        return {
            "dry_run": dry_run,
            "idle_hours": idle_hours,
            "matched_count": 0,
            "archived_count": 0,
            "tab_ids": [],
        }

    pinned_ids = await asyncio.to_thread(get_chat_sidebar_preferences_store().get_all_pinned)
    stores_by_tab: dict[str, AgentStreamStore] = {}
    paths_by_tab: dict[str, Any] = {}
    for tab in candidates:
        ws_ns, sess_ns = tab_stream_identity(tab.id, tab.workspace_id, tab.managed_session_id)
        store = AgentStreamStore(ws_ns, sess_ns)
        stores_by_tab[tab.id] = store
        paths_by_tab[tab.id] = store.path
    summaries = await asyncio.to_thread(read_stream_summaries_batch_sync, paths_by_tab)

    eligible: list[TerminalTab] = []
    for tab in candidates:
        if tab.id in pinned_ids:
            continue
        session = (
            manager.sessions.get(tab.managed_session_id)
            if manager is not None and tab.managed_session_id
            else None
        )
        if session is not None and (
            session.status
            in {
                ManagedSessionStatus.SPAWNING,
                ManagedSessionStatus.WORKING,
                ManagedSessionStatus.NEEDS_INPUT,
            }
            or session.runtime_status in {AgentRuntimeStatus.WORKING, AgentRuntimeStatus.ATTENTION}
            or bool(session.pending_call_ids or session.processing_call_ids)
        ):
            continue

        if await _tab_has_unfinished_turn(stores_by_tab[tab.id]):
            continue

        summary = summaries.get(tab.id)
        timestamps = [
            _as_utc(summary.last_activity_at) if summary is not None else None,
            (
                _as_utc(summary.excerpt.written_at)
                if summary is not None and summary.excerpt is not None
                else None
            ),
            _as_utc(session.last_activity_at) if session is not None else None,
            _as_utc(tab.last_viewed_at),
            _as_utc(tab.created_at),
        ]
        valid_ts = [ts for ts in timestamps if ts is not None]
        latest = max(valid_ts) if valid_ts else None
        if latest is None or latest > cutoff:
            continue
        eligible.append(tab)

    archived_ids: list[str] = []
    with ttyd_manager.defer_state_save():
        for tab in eligible:
            if dry_run:
                archived_ids.append(tab.id)
                continue
            try:
                session = (
                    manager.sessions.get(tab.managed_session_id)
                    if manager is not None and tab.managed_session_id
                    else None
                )
                if (
                    manager is not None
                    and session is not None
                    and not session.archived
                    and session.workspace_id in manager.workspaces
                ):
                    await manager.archive_session(session.workspace_id, session.id)
                    archived_ids.append(tab.id)
                else:
                    archived = await ttyd_manager.archive_tab(tab.id)
                    if archived is not None:
                        archived_ids.append(tab.id)
            except Exception:
                logger.warning(
                    "Failed to auto-archive idle Feishu triage tab %s",
                    tab.id,
                    exc_info=True,
                )

    return {
        "dry_run": dry_run,
        "idle_hours": idle_hours,
        "matched_count": len(eligible),
        "archived_count": 0 if dry_run else len(archived_ids),
        "tab_ids": archived_ids,
    }
