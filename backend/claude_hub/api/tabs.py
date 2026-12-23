import asyncio
import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from typing import Any, AsyncIterator, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..auth.dependencies import get_current_user
from ..config import settings
from ..models import (
    AgentStreamEventType,
    AgentType,
    ExecutionTarget,
    ManagedSession,
    SessionKind,
    StartTaskRequest,
    SwitchEnvRequest,
    TerminalAgentStatus,
    TerminalTab,
    TerminalTabCreate,
    TerminalTabUpdate,
    User,
    WorkspaceEnsure,
    WorkspaceTaskCreate,
    WorkspaceTaskMode,
    WorkspaceTaskStatus,
)
from ..models.schemas import TaskExecutionControl, TaskSourceReference
from ..services import chat_sidebar_preferences, ttyd_manager, workspace_manager
from ..services.agent_stream.maso_http import MasoServiceUnavailable
from ..services.agent_stream.providers.spec import all_specs
from ..services.ttyd_manager import (
    TabCleanupPendingError,
    TabLimitExceededError,
    TabStartupTimeoutError,
    TabStateError,
)
from .agent_stream import (
    _get_tab_tailer_manager,
    _get_tailer_manager,
    _terminal_tab_stream_session,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/tabs", tags=["tabs"])

_MANAGED_CODEX_HOT_ENV_KEYS = frozenset({"CODEX_MODEL", "CODEX_REASONING_EFFORT", "CODEX_FAST"})
# Derived from the ProviderSpec registry: a running tab may hot-update its
# model key, fast-mode key, plus every reasoning-effort key the transport reads.
_DOT_MODEL_HOT_ENV_KEYS = {
    spec.id.value: frozenset(
        key
        for key in ((spec.model_env_key, spec.fast_env_key) + spec.effort_env_keys)
        if key is not None
    )
    for spec in all_specs().values()
    if spec.model_env_key is not None or spec.fast_env_key is not None or spec.effort_env_keys
}


def _managed_chat_session_for_tab(tab_id: str) -> ManagedSession | None:
    tab = ttyd_manager.get_tab(tab_id)
    if tab is None or tab.session_kind.value != "chat":
        return None
    # A direct Chat may carry ``workspace_id`` purely as display/grouping
    # metadata. Runtime ownership is proven only by the managed identity or a
    # managed Workspace role; never fence a direct Chat on workspace_id alone.
    if not tab.managed_session_id and tab.workspace_role is None:
        return None
    if not tab.managed_session_id:
        raise HTTPException(
            status_code=409,
            detail="Managed Chat backing tab is missing its managed session identity",
        )
    session = workspace_manager.sessions.get(tab.managed_session_id)
    if session is None or session.tab_id != tab.id:
        raise HTTPException(
            status_code=409,
            detail="Managed Chat backing tab is not attached to a live managed session",
        )
    return session


def _reject_managed_chat_tab_mutation(tab_id: str) -> None:
    if _managed_chat_session_for_tab(tab_id) is not None:
        raise HTTPException(
            status_code=409,
            detail="Use the Workspace session controls to modify a managed Chat tab",
        )


def _is_dot_execution_tab(tab_id: str) -> bool:
    from ..services.dot import get_dot_service
    from ..services.dot.execution import execution_pending_for

    service = get_dot_service()
    return service.is_dot_tab(tab_id) or execution_pending_for(service, tab_id)


@asynccontextmanager
async def _dot_tab_mutation_guard(tab_id: str) -> AsyncIterator[None]:
    """Serialize current/pending Dot tab mutations with setup and replacement."""
    if not _is_dot_execution_tab(tab_id):
        yield
        return
    from ..services.dot import get_dot_service
    from ..services.dot.execution import recover_execution_locked

    service = get_dot_service()
    async with service.setup_lock():
        await recover_execution_locked(service)
        yield


def _reject_dot_execution_mutation(tab_id: str) -> None:
    if _is_dot_execution_tab(tab_id):
        raise HTTPException(
            status_code=409,
            detail="Use Dot → Edit → Execution backend to change Dot's provider or environment.",
        )


def _validate_dot_model_update(tab_id: str, req: SwitchEnvRequest) -> None:
    if not _is_dot_execution_tab(tab_id):
        return
    tab = ttyd_manager.get_tab(tab_id)
    if tab is None:
        raise KeyError(tab_id)
    changed = {
        key for key in tab.env.keys() | req.env.keys() if tab.env.get(key) != req.env.get(key)
    }
    # The existing composer picker sends a full env copy. Keep only its model/
    # reasoning delta in place; credentials and launch settings still replace Dot.
    allowed = _DOT_MODEL_HOT_ENV_KEYS.get(tab.agent_type.value, frozenset())
    if changed - allowed or (req.solo_mode is not None and req.solo_mode != tab.solo_mode):
        _reject_dot_execution_mutation(tab_id)


def _validate_managed_chat_env_update(session: ManagedSession, req: SwitchEnvRequest) -> None:
    if session.agent_type.value != "codex":
        return
    changed = {
        key
        for key in session.env.keys() | req.env.keys()
        if session.env.get(key) != req.env.get(key)
    }
    unsupported = sorted(changed - _MANAGED_CODEX_HOT_ENV_KEYS)
    if unsupported:
        raise HTTPException(
            status_code=409,
            detail=(
                "Codex managed Chat can change only model/reasoning settings in place; "
                "create a new session to change: " + ", ".join(unsupported)
            ),
        )
    if req.solo_mode is not None and req.solo_mode != session.solo_mode:
        raise HTTPException(
            status_code=409,
            detail="Create a new Codex managed Chat session to change solo mode",
        )


class TabOrderUpdate(BaseModel):
    tab_ids: List[str]


class ChatSidebarPreferencesResponse(BaseModel):
    pinned_tab_ids: List[str]


class ChatPinUpdate(BaseModel):
    pinned: bool


class LegacyBrowserPinsMigration(BaseModel):
    pinned_tab_ids: List[str]


class BulkArchiveTabsRequest(BaseModel):
    tab_ids: List[str]


class SweepFeishuTriageRequest(BaseModel):
    idle_hours: float = 2.0
    dry_run: bool = False


class DispatchBackgroundTaskRequest(BaseModel):
    """Lightweight one-click in-chat dispatch to an isolated workspace background task."""

    title: Optional[str] = Field(default=None, max_length=200)
    prompt: Optional[str] = Field(default=None, max_length=12000)
    workspace_id: Optional[str] = Field(default=None, max_length=128)
    cwd: Optional[str] = Field(default=None, max_length=1024)
    task_mode: Literal["reviewed", "autonomous", "subagent"] = "reviewed"


class ForkTabRequest(BaseModel):
    """Body for forking a tab from a specific turn.

    ``turn_id`` names the provider turn directly. A client that only holds the
    newest slice of a long transcript cannot compute a conversation-wide
    ordinal, so the Hub resolves it from the durable stream instead of slicing
    at a tail-local index. ``request_id`` is the client's idempotency key for
    one user action: replaying it returns the tab the first delivery created.
    """

    ordinal: int
    turn_id: Optional[str] = None
    request_id: Optional[str] = Field(default=None, max_length=128)


_DISPLAY_WS_CACHE_TTL_SECONDS = 600.0
_DISPLAY_WS_CACHE_STALE_SECONDS = 86400.0
_DISPLAY_WS_CACHE_MAX_ENTRIES = 8192
_DISPLAY_WS_DEFAULT_PROBE_BUDGET_SECONDS = 0.25
_DISPLAY_WS_CACHE_LOCK = threading.Lock()
_DISPLAY_WS_CACHE: OrderedDict[tuple[Any, str], tuple[float, tuple[str, str] | None]] = (
    OrderedDict()
)
_DISPLAY_WS_INFLIGHT: dict[tuple[Any, str], threading.Event] = {}
_DISPLAY_WS_BG_WARMING: set[tuple[Any, str]] = set()
_DISPLAY_WS_BG_TASKS: set[asyncio.Task[Any]] = set()


def _workspaces_cache_fingerprint(
    workspaces: Mapping[str, Any] | None = None,
) -> tuple[tuple[str, str, str, tuple[str, ...], str], ...]:
    source = workspace_manager.workspaces if workspaces is None else workspaces
    return tuple(
        sorted(
            (ws.id, ws.name, ws.path, tuple(ws.member_paths), ws.target.value)
            for ws in source.values()
        )
    )


def _lookup_cached_display_workspaces(
    cwds: Iterable[str],
    fingerprint: tuple[tuple[str, str, str, tuple[str, ...], str], ...],
) -> tuple[dict[str, tuple[str, str] | None], list[str]]:
    now = time.monotonic()
    resolved: dict[str, tuple[str, str] | None] = {}
    misses: list[str] = []
    with _DISPLAY_WS_CACHE_LOCK:
        for cwd in dict.fromkeys(cwds):
            key = (fingerprint, cwd)
            cached = _DISPLAY_WS_CACHE.get(key)
            if cached is not None and (age := now - cached[0]) <= _DISPLAY_WS_CACHE_STALE_SECONDS:
                resolved[cwd] = cached[1]
                if age <= _DISPLAY_WS_CACHE_TTL_SECONDS:
                    _DISPLAY_WS_CACHE.move_to_end(key)
                    continue
            misses.append(cwd)
    return resolved, misses


def _resolve_display_workspaces_sync(
    cwds: Iterable[str],
    fingerprint: tuple[tuple[str, str, str, tuple[str, ...], str], ...],
    *,
    probe_budget_seconds: float | None = None,
) -> dict[str, tuple[str, str] | None]:
    from ..services.workspace_identity import resolve_singleflight_display_workspace

    resolved, misses = _lookup_cached_display_workspaces(cwds, fingerprint)
    deadline = time.monotonic() + probe_budget_seconds if probe_budget_seconds is not None else None
    for cwd in misses:
        if deadline is not None and time.monotonic() >= deadline:
            break
        ok, value = resolve_singleflight_display_workspace(
            cwd,
            fingerprint,
            cache=_DISPLAY_WS_CACHE,
            lock=_DISPLAY_WS_CACHE_LOCK,
            inflight=_DISPLAY_WS_INFLIGHT,
            ttl_seconds=_DISPLAY_WS_CACHE_TTL_SECONDS,
            max_entries=_DISPLAY_WS_CACHE_MAX_ENTRIES,
            resolver=workspace_manager.find_workspace_for_local_path,
            deadline=deadline,
        )
        if ok:
            resolved[cwd] = value
    return resolved


def _schedule_display_ws_background_warm(
    cwds: Sequence[str],
    fingerprint: tuple[tuple[str, str, str, tuple[str, ...], str], ...],
) -> None:
    from ..services.workspace_identity import schedule_display_ws_background_warm

    schedule_display_ws_background_warm(
        cwds,
        fingerprint,
        lock=_DISPLAY_WS_CACHE_LOCK,
        warming=_DISPLAY_WS_BG_WARMING,
        bg_tasks=_DISPLAY_WS_BG_TASKS,
        batch_resolver=_resolve_display_workspaces_sync,
    )


async def _attach_display_workspaces(
    tabs: list[TerminalTab],
    *,
    probe_budget_seconds: float | None = _DISPLAY_WS_DEFAULT_PROBE_BUDGET_SECONDS,
) -> None:
    """Populate display-only workspace attribution for manual local tabs without taking ownership."""
    ordered_cwds = list(
        dict.fromkeys(
            cwd
            for tab in tabs
            if not getattr(tab, "workspace_id", None)
            and getattr(tab, "workspace_role", None) is None
            and not getattr(tab, "managed_session_id", None)
            and (cwd := (getattr(tab, "cwd", None) or "").strip())
        )
    )
    if not ordered_cwds:
        return
    fingerprint = _workspaces_cache_fingerprint()
    resolved = await asyncio.to_thread(
        _resolve_display_workspaces_sync,
        ordered_cwds,
        fingerprint,
        probe_budget_seconds=probe_budget_seconds,
    )
    _, still_unfresh = _lookup_cached_display_workspaces(ordered_cwds, fingerprint)
    if still_unfresh:
        _schedule_display_ws_background_warm(still_unfresh, fingerprint)

    for tab in tabs:
        if (
            getattr(tab, "workspace_id", None)
            or getattr(tab, "workspace_role", None) is not None
            or getattr(tab, "managed_session_id", None)
        ):
            continue
        cwd = (getattr(tab, "cwd", None) or "").strip()
        if not cwd:
            continue
        match = resolved.get(cwd)
        if match is not None and hasattr(tab, "display_workspace_id"):
            tab.display_workspace_id, tab.display_workspace_name = match


def _is_subagent_tab(tab: TerminalTab) -> bool:
    return bool(tab.subagent_id or tab.parent_tab_id)


def _is_internal_workspace_tab(tab: TerminalTab) -> bool:
    return bool(tab.workspace_role is not None or tab.managed_session_id or tab.workspace_id)


@router.get("", response_model=List[TerminalTab])
async def list_tabs(
    include_subagents: bool = Query(default=True),
    include_internal: bool = Query(default=True),
    current_user: User = Depends(get_current_user),
) -> List[TerminalTab]:
    """List all terminal tabs."""
    tabs = ttyd_manager.list_tabs()
    if not include_subagents:
        tabs = [tab for tab in tabs if not _is_subagent_tab(tab)]
    if not include_internal:
        tabs = [tab for tab in tabs if not _is_internal_workspace_tab(tab)]
    # Attach the unread flag (computed from the event stream) so the sidebar
    # can highlight tabs with unread completed turns.
    processes = [
        process for tab in tabs if (process := ttyd_manager.processes.get(tab.id)) is not None
    ]
    unread_by_id = await ttyd_manager.compute_tabs_unread(processes)
    for tab in tabs:
        if tab.id in unread_by_id:
            tab.is_unread = unread_by_id[tab.id]
    await _attach_display_workspaces(tabs)
    return tabs


@router.get("/status", response_model=List[TerminalAgentStatus])
async def list_tab_statuses(
    include_subagents: bool = Query(default=True),
    current_user: User = Depends(get_current_user),
) -> List[TerminalAgentStatus]:
    """List best-effort runtime statuses for terminal agents."""
    statuses = await ttyd_manager.list_tab_agent_statuses()
    if not include_subagents:
        subagent_tab_ids = {tab.id for tab in ttyd_manager.list_tabs() if _is_subagent_tab(tab)}
        if subagent_tab_ids:
            statuses = [status for status in statuses if status.tab_id not in subagent_tab_ids]
    return statuses


async def _wait_for_disconnect(request: Request) -> None:
    """Wait for the ASGI disconnect emitted after the request body is consumed."""
    while True:
        message = await request.receive()
        if message["type"] == "http.disconnect":
            return


async def _rollback_create_task(create_task: asyncio.Task[TerminalTab]) -> None:
    """Cancel an in-flight create or delete its unacknowledged result."""
    if not create_task.done():
        create_task.cancel()
    try:
        created = await create_task
    except asyncio.CancelledError:
        return
    except Exception:
        # TTYDManager owns rollback for failed startup before registration.
        return
    if not await ttyd_manager.delete_tab(created.id):
        raise RuntimeError(f"newly created tab {created.id} was not registered for rollback")


async def _finish_create_rollback(create_task: asyncio.Task[TerminalTab]) -> None:
    """Finish request-owned rollback despite repeated handler cancellation."""
    rollback_task = asyncio.create_task(_rollback_create_task(create_task))
    while not rollback_task.done():
        try:
            await asyncio.shield(rollback_task)
        except asyncio.CancelledError:
            continue
    await rollback_task


@router.post("", response_model=TerminalTab, status_code=201)
async def create_tab(
    tab: TerminalTabCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
) -> TerminalTab:
    """Create a new terminal tab."""
    logger.info(
        f"Received create_tab request: name={tab.name}, solo_mode={tab.solo_mode}, shell={tab.shell}, cwd={tab.cwd}, agent_type={tab.agent_type}, session_kind={tab.session_kind}, target={tab.target}, remote_profile_id={tab.remote_profile_id}, agent_session_id={tab.agent_session_id}, user={current_user.email}"
    )
    create_task = asyncio.create_task(
        ttyd_manager.create_tab(
            name=tab.name,
            shell=tab.shell,
            cwd=tab.cwd,
            solo_mode=tab.solo_mode,
            agent_type=tab.agent_type,
            session_kind=tab.session_kind,
            chat_mode=tab.chat_mode,
            target=tab.target,
            remote_profile_id=tab.remote_profile_id,
            remote_cwd=tab.remote_cwd,
            remote_reconnect=tab.remote_reconnect,
            env=tab.env,
            agent_session_id=tab.agent_session_id,
        )
    )
    disconnect_task = asyncio.create_task(_wait_for_disconnect(request))
    try:
        done, _ = await asyncio.wait(
            {create_task, disconnect_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if disconnect_task in done:
            await _finish_create_rollback(create_task)
            raise HTTPException(
                status_code=499, detail="Client disconnected; tab creation rolled back"
            )
        created = await create_task
        await _attach_display_workspaces([created])
        return created
    except asyncio.CancelledError:
        # Server shutdown/reload can cancel the handler without producing an
        # ASGI disconnect event. The child task must not outlive its request.
        await _finish_create_rollback(create_task)
        raise
    except TabLimitExceededError as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    except TabStartupTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except MasoServiceUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        disconnect_task.cancel()
        with suppress(asyncio.CancelledError):
            await disconnect_task


@router.put("/order")
async def update_tab_order(
    order: TabOrderUpdate,
    current_user: User = Depends(get_current_user),
) -> dict[str, bool]:
    """Update the order of tabs."""
    logger.info(f"Updating tab order: {order.tab_ids}, user={current_user.email}")
    ttyd_manager.set_tab_order(order.tab_ids)
    return {"success": True}


def _valid_pinnable_tab_ids() -> set[str]:
    """Ids this user may pin: plain Chat tabs, live or archived.

    The pin list only needs four identity fields, so read the runtime records
    directly instead of materializing a full ``TerminalTab`` schema per tab.
    The schema path cost ~230 ms for a 2.6k-tab Hub on an endpoint the Chat
    sidebar polls, which is pure validation work for fields nobody reads.
    """
    return {
        process.tab_id
        for process in ttyd_manager.processes.values()
        if process.session_kind.value == "chat"
        and not process.workspace_id
        and not (process.subagent_id or process.parent_tab_id)
    }


@router.get("/sidebar-preferences", response_model=ChatSidebarPreferencesResponse)
async def get_chat_sidebar_preferences(
    current_user: User = Depends(get_current_user),
) -> ChatSidebarPreferencesResponse:
    """Return this server user's Chat sidebar preferences."""
    valid_tab_ids = _valid_pinnable_tab_ids()
    pinned_tab_ids = chat_sidebar_preferences.get_store().get_pinned(current_user.open_id)
    return ChatSidebarPreferencesResponse(
        pinned_tab_ids=[tab_id for tab_id in pinned_tab_ids if tab_id in valid_tab_ids]
    )


@router.post(
    "/sidebar-preferences/migrate-browser-pins",
    response_model=ChatSidebarPreferencesResponse,
)
async def migrate_browser_chat_pins(
    migration: LegacyBrowserPinsMigration,
    current_user: User = Depends(get_current_user),
) -> ChatSidebarPreferencesResponse:
    """Merge valid legacy localStorage pins once, then use only server state."""
    valid_tab_ids = _valid_pinnable_tab_ids()
    legacy_ids = [tab_id for tab_id in migration.pinned_tab_ids if tab_id in valid_tab_ids]
    pinned_tab_ids = chat_sidebar_preferences.get_store().migrate_browser_pins(
        current_user.open_id, legacy_ids
    )
    return ChatSidebarPreferencesResponse(
        pinned_tab_ids=[tab_id for tab_id in pinned_tab_ids if tab_id in valid_tab_ids]
    )


@router.put(
    "/sidebar-preferences/pins/{tab_id}",
    response_model=ChatSidebarPreferencesResponse,
)
async def update_chat_pin(
    tab_id: str,
    update: ChatPinUpdate,
    current_user: User = Depends(get_current_user),
) -> ChatSidebarPreferencesResponse:
    """Idempotently pin or unpin one Chat without whole-list lost updates."""
    valid_tab_ids = _valid_pinnable_tab_ids()
    if update.pinned and tab_id not in valid_tab_ids:
        raise HTTPException(status_code=404, detail="Chat tab not found")
    pinned_tab_ids = chat_sidebar_preferences.get_store().set_pinned(
        current_user.open_id, tab_id, update.pinned
    )
    return ChatSidebarPreferencesResponse(
        pinned_tab_ids=[value for value in pinned_tab_ids if value in valid_tab_ids]
    )


@router.post("/{tab_id}/duplicate", response_model=TerminalTab, status_code=201)
async def duplicate_tab(
    tab_id: str,
    current_user: User = Depends(get_current_user),
) -> TerminalTab:
    """Duplicate a terminal tab, preserving launch configuration like solo mode.

    Returns 404 if the source tab is missing and 429 at the live tab limit.
    """
    logger.info(f"Duplicating tab {tab_id}, user={current_user.email}")
    _reject_managed_chat_tab_mutation(tab_id)
    try:
        tab = await ttyd_manager.duplicate_tab(tab_id)
    except TabLimitExceededError as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    except TabStartupTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not tab:
        raise HTTPException(status_code=404, detail="Tab not found")
    await _attach_display_workspaces([tab])
    return tab


class HandoffNewTabRequest(BaseModel):
    """Options for creating a clean continuation Chat tab with a pre-filled handoff draft."""

    extra_instruction: Optional[str] = Field(
        default=None,
        max_length=2000,
        description="Optional extra next-step instruction appended to the draft.",
    )
    name: Optional[str] = Field(
        default=None,
        max_length=200,
        description="Optional override title for the new continuation Chat tab.",
    )
    share_text: Optional[str] = Field(
        default=None,
        max_length=4000,
        description="Optional Copy Link header built by the frontend deepLink utility.",
    )


class HandoffNewTabResponse(BaseModel):
    """Result of one-click clean-tab continuation."""

    tab: TerminalTab
    source_tab_id: str
    predecessor_tab_id: str
    draft_text: str
    summary_mode: Literal["deterministic"] = "deterministic"
    elapsed_ms: int
    draft_bytes: int


class TabTurnDigestItem(BaseModel):
    """One turn entry in a compact multi-turn conversation digest."""

    turn_number: int
    turn_id: str
    user_text: str
    assistant_text: str
    tool_summaries: List[str] = Field(default_factory=list)


class TabHistoryDigestResponse(BaseModel):
    """Compact, secret-redacted multi-turn history digest for a Chat tab."""

    tab_id: str
    tab_name: str
    workspace_id: str
    stream_session_id: str
    mode: Literal["overview", "turn", "search"]
    total_turns: int
    matched_turns: int
    turn_filter: Optional[int] = None
    search_query: Optional[str] = None
    compaction_summary: Optional[str] = None
    turns: List[TabTurnDigestItem] = Field(default_factory=list)
    edited_files: List[str] = Field(default_factory=list)
    markdown: str
    digest_bytes: int


class TabEfficiencyResponse(BaseModel):
    """Lightweight read-only efficiency status and main-window banner state for a Chat tab."""

    tab_id: str
    snapshot: dict[str, Any]
    banner: dict[str, Any]
    predecessor_tab_id: Optional[str] = None
    successor_tab_ids: List[str] = Field(default_factory=list)


async def resolve_and_build_tab_history_digest(
    tab_id: str,
    *,
    turn: Optional[int] = None,
    search: Optional[str] = None,
) -> TabHistoryDigestResponse:
    """Resolve direct or workspace-managed Chat stream identity and return a compact digest."""
    from ..services.context_handoff import build_tab_history_digest
    from ..services.terminal_runtime.manager.status import tab_stream_identity

    tab = ttyd_manager.get_tab(tab_id)
    if tab is not None:
        ws_id = tab.workspace_id
        if not ws_id and tab.managed_session_id:
            ms = workspace_manager.sessions.get(tab.managed_session_id)
            if ms is not None:
                ws_id = ms.workspace_id
        ws_ns, sess_ns = tab_stream_identity(tab.id, ws_id, tab.managed_session_id)
        tab_name = tab.name
        resolved_tab_id = tab.id
    else:
        ms = workspace_manager.sessions.get(tab_id)
        if ms is None:
            raise HTTPException(status_code=404, detail="Tab not found")
        ws_ns, sess_ns = tab_stream_identity(ms.tab_id or ms.id, ms.workspace_id, ms.id)
        tab_name = ms.title or ms.id
        resolved_tab_id = ms.tab_id or ms.id

    digest = await build_tab_history_digest(
        tab_id=resolved_tab_id,
        tab_name=tab_name,
        stream_namespace=(ws_ns, sess_ns),
        turn=turn,
        search=search,
    )
    return TabHistoryDigestResponse(**digest.to_dict())


@router.get("/{tab_id}/history", response_model=TabHistoryDigestResponse)
async def get_tab_history_digest(
    tab_id: str,
    turn: Optional[int] = Query(default=None, ge=1, description="1-based turn number to inspect."),
    search: Optional[str] = Query(
        default=None,
        max_length=500,
        description="Case-insensitive keyword filter across turns.",
    ),
    current_user: User = Depends(get_current_user),
) -> TabHistoryDigestResponse:
    """Return a compact, secret-redacted (<= 12 KiB) multi-turn history digest for a Chat tab."""
    return await resolve_and_build_tab_history_digest(tab_id, turn=turn, search=search)


@router.get("/{tab_id}/efficiency", response_model=TabEfficiencyResponse)
async def get_tab_efficiency(
    tab_id: str,
    current_user: User = Depends(get_current_user),
) -> TabEfficiencyResponse:
    """Return live O(1) efficiency metrics and banner trigger state for a Chat tab."""
    from dataclasses import replace as dataclass_replace

    from ..services.agent_stream.store import AgentStreamStore
    from ..services.context_handoff import get_handoff_links
    from ..services.efficiency_tracker import (
        EfficiencySnapshot,
        evaluate_main_chat_banner,
        hydrate_snapshot_from_events,
    )
    from ..services.model_context_profiles import (
        DEFAULT_CACHE_TTL_SECONDS,
        infer_model_from_tab_env,
        resolve_model_context_profile,
    )

    tab = ttyd_manager.get_tab(tab_id)
    if not tab:
        raise HTTPException(status_code=404, detail="Tab not found")

    from ..services.terminal_runtime.manager.status import tab_stream_identity

    ws_id = tab.workspace_id
    if not ws_id and tab.managed_session_id:
        ms = workspace_manager.sessions.get(tab.managed_session_id)
        if ms is not None:
            ws_id = ms.workspace_id
    ws_ns, sess_ns = tab_stream_identity(tab.id, ws_id, tab.managed_session_id)
    snap: Optional[EfficiencySnapshot] = None
    transport: Any = None
    try:
        tailer = None
        if tab.managed_session_id and ws_id:
            tailer = _get_tailer_manager().get_tailer(sess_ns)
        if tailer is None:
            tab_mgr = _get_tab_tailer_manager()
            tailer = tab_mgr.get_tailer(sess_ns) or tab_mgr.get_tailer(f"terminal-tab-{tab_id}")
        transport = getattr(tailer, "native_transport", None) if tailer is not None else None
        probe = getattr(transport, "efficiency_snapshot", None)
        if callable(probe):
            snap = probe()
    except Exception:
        snap = None

    if snap is None or (
        snap.last_call_input_tokens is None
        and snap.compaction_count == 0
        and not snap.turn_in_flight
    ):
        try:
            store = AgentStreamStore(ws_ns, sess_ns)
            projection = await store.read_efficiency_projection()
            hydrated = hydrate_snapshot_from_events(
                projection.events,
                tool_starts_by_turn=projection.tool_starts_by_turn,
                agent_type=tab.agent_type.value,
            )
            if snap is None:
                snap = hydrated
            elif (
                hydrated.last_call_input_tokens is not None
                or hydrated.compaction_count > 0
                or hydrated.metering_unavailable
            ):
                snap = hydrated
        except Exception:
            if snap is None:
                snap = EfficiencySnapshot()

    live_model_fn = getattr(transport, "current_model", None) if transport is not None else None
    live_model = live_model_fn() if callable(live_model_fn) else None
    effective_model = (
        live_model.strip()
        if isinstance(live_model, str) and live_model.strip()
        else (snap.model or infer_model_from_tab_env(tab.env, tab.agent_type.value))
    )
    detected_ttl = (
        snap.cache_ttl_seconds
        if snap.cache_ttl_seconds > 0 and snap.cache_ttl_seconds != DEFAULT_CACHE_TTL_SECONDS
        else None
    )
    profile = resolve_model_context_profile(
        tab.agent_type.value,
        effective_model,
        detected_context_window=snap.context_window,
        detected_cache_ttl_seconds=detected_ttl,
    )
    snap = dataclass_replace(
        snap,
        cache_ttl_seconds=profile.cache_ttl_seconds,
        context_window=profile.context_window,
        model=effective_model or snap.model,
    )
    banner = evaluate_main_chat_banner(snap, profile=profile)
    links = get_handoff_links(tab_id)
    return TabEfficiencyResponse(
        tab_id=tab_id,
        snapshot=snap.to_dict(),
        banner=banner.to_dict(),
        predecessor_tab_id=links.get("predecessor_tab_id"),
        successor_tab_ids=list(links.get("successor_tab_ids") or []),
    )


@router.post("/{tab_id}/handoff-new-tab", response_model=HandoffNewTabResponse, status_code=201)
async def handoff_new_tab(
    tab_id: str,
    request: Request,
    req: Optional[HandoffNewTabRequest] = None,
    current_user: User = Depends(get_current_user),
) -> HandoffNewTabResponse:
    """Create a clean continuation Chat tab with a pre-filled editable handoff summary."""
    from ..models.subagent import SUBAGENT_ID_ENV
    from ..services.context_handoff import (
        build_handoff_package,
        handoff_tab_name,
        record_handoff_link,
    )

    body = req or HandoffNewTabRequest()
    _reject_managed_chat_tab_mutation(tab_id)
    source = ttyd_manager.get_tab(tab_id)
    if not source:
        raise HTTPException(status_code=404, detail="Tab not found")
    if source.session_kind != SessionKind.CHAT:
        raise HTTPException(
            status_code=409,
            detail="Handoff to a clean tab is only supported for structured Chat tabs",
        )

    from ..services.terminal_runtime.manager.status import tab_stream_identity

    src_ws_ns, src_sess_ns = tab_stream_identity(
        source.id, source.workspace_id, source.managed_session_id
    )
    origin = (
        f"{request.url.scheme}://{request.url.netloc}"
        if request.url and request.url.netloc
        else "http://localhost:8173"
    )
    pkg = await build_handoff_package(
        source_tab_id=source.id,
        source_tab_name=source.name,
        cwd=source.cwd if source.target == ExecutionTarget.LOCAL else None,
        stream_namespace=(src_ws_ns, src_sess_ns),
        extra_instruction=body.extra_instruction,
        share_text=body.share_text,
        origin=origin,
    )

    copied_env = {k: v for k, v in source.env.items() if k != SUBAGENT_ID_ENV}
    new_name = (body.name or "").strip() or handoff_tab_name(source.name)
    try:
        new_tab = await ttyd_manager.create_tab(
            name=new_name,
            shell=source.shell,
            cwd=source.cwd,
            solo_mode=source.solo_mode,
            agent_type=source.agent_type,
            target=source.target,
            remote_profile_id=source.remote_profile_id,
            remote_cwd=source.remote_cwd,
            remote_reconnect=source.remote_reconnect,
            remote_forward_port=getattr(source, "remote_forward_port", None),
            workspace_id=source.workspace_id,
            workspace_name=source.workspace_name,
            env=copied_env,
            agent_session_id=None,
            cursor_transport=source.cursor_transport,
            cursor_data_dir=source.cursor_data_dir,
            cursor_cli_version=source.cursor_cli_version,
            session_kind=SessionKind.CHAT,
            chat_mode=source.chat_mode,
        )
    except TabLimitExceededError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from None
    except TabStartupTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from None
    except MasoServiceUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    record_handoff_link(source.id, new_tab.id)
    await _attach_display_workspaces([new_tab])
    logger.info(
        "Created handoff tab %s from %s (mode=%s, bytes=%d, elapsed=%dms, user=%s)",
        new_tab.id,
        source.id,
        pkg.summary_mode,
        pkg.draft_bytes,
        pkg.elapsed_ms,
        current_user.email,
    )
    return HandoffNewTabResponse(
        tab=new_tab,
        source_tab_id=source.id,
        predecessor_tab_id=source.id,
        draft_text=pkg.draft_text,
        summary_mode=pkg.summary_mode,
        elapsed_ms=pkg.elapsed_ms,
        draft_bytes=pkg.draft_bytes,
    )


@router.post("/{tab_id}/fork", response_model=TerminalTab, status_code=201)
async def fork_tab(
    tab_id: str,
    req: ForkTabRequest,
    current_user: User = Depends(get_current_user),
) -> TerminalTab:
    """Fork a new tab from a specific turn (0-based ordinal, inclusive).

    The forked tab copies the source's structured history up to and including
    the given turn and starts a fresh provider conversation with the same
    launch configuration. Returns 404 if the source tab is missing, 400 if
    the ordinal is out of range, and 429 if the source tab's fork cap is
    reached; a repeated ``request_id`` replays the tab the first delivery made.
    """
    logger.info(f"Forking tab {tab_id} at ordinal {req.ordinal}, user={current_user.email}")
    _reject_managed_chat_tab_mutation(tab_id)
    try:
        tab = await ttyd_manager.fork_tab(tab_id, req.ordinal, req.turn_id, req.request_id)
    except TabLimitExceededError as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not tab:
        raise HTTPException(status_code=404, detail="Tab not found")
    await _attach_display_workspaces([tab])
    return tab


@router.post("/{tab_id}/switch-env", response_model=TerminalTab)
async def switch_tab_env(
    tab_id: str,
    req: SwitchEnvRequest,
    current_user: User = Depends(get_current_user),
) -> TerminalTab:
    """Hot-swap environment variables and/or solo mode for a live local Claude/Codex tab.

    Rewrites the launch wrapper (and settings.json for Claude) and uses
    ``tmux respawn-pane -k`` to relaunch the agent with resume flags so
    conversation history is preserved (``--resume`` for Claude,
    ``codex resume --last`` for Codex).
    Returns 400 for non-Claude/Codex, remote, or stopped tabs.
    """
    async with _dot_tab_mutation_guard(tab_id):
        return await _switch_tab_env_locked(tab_id, req, current_user)


async def _switch_tab_env_locked(
    tab_id: str,
    req: SwitchEnvRequest,
    current_user: User,
    *,
    allow_dot_setup: bool = False,
) -> TerminalTab:
    """Apply an env change after the caller has serialized Dot ownership when needed."""
    logger.info(
        "switch_env for tab %s: %d env vars, solo_mode=%s, user=%s",
        tab_id,
        len(req.env),
        req.solo_mode,
        current_user.email,
    )
    managed_session = _managed_chat_session_for_tab(tab_id)
    try:
        if managed_session is None:
            if not allow_dot_setup:
                _validate_dot_model_update(tab_id, req)
            tab = await ttyd_manager.switch_env(tab_id, req.env, solo_mode=req.solo_mode)
        else:
            async with workspace_manager.managed_chat_configuration_guard(
                managed_session.id
            ) as guarded_session:
                manager = _get_tailer_manager()
                if await manager.turn_in_flight(guarded_session):
                    raise HTTPException(
                        status_code=409,
                        detail="Wait for the managed Chat turn before changing configuration",
                    )
                _validate_managed_chat_env_update(guarded_session, req)
                previous_tab = ttyd_manager.get_tab(tab_id)
                if previous_tab is None:
                    raise KeyError(tab_id)
                tab = await ttyd_manager.switch_env(tab_id, req.env, solo_mode=req.solo_mode)
                try:
                    updated = workspace_manager.update_managed_chat_configuration(
                        guarded_session.id,
                        tab_id=tab.id,
                        env=dict(tab.env),
                        solo_mode=tab.solo_mode,
                    )
                except Exception:
                    try:
                        await ttyd_manager.switch_env(
                            tab_id,
                            dict(previous_tab.env),
                            solo_mode=previous_tab.solo_mode,
                        )
                    except Exception:
                        logger.exception(
                            "Failed to roll back managed Chat tab configuration tab_id=%s",
                            tab_id,
                        )
                    raise
                manager.set_env(updated, dict(updated.env))
    except KeyError:
        raise HTTPException(status_code=404, detail="Tab not found") from None
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        status_code = 409 if managed_session is not None else 400
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc

    if managed_session is None and tab.session_kind.value == "chat":
        session = _terminal_tab_stream_session(tab_id)
        if session is not None:
            _get_tab_tailer_manager().set_env(session, dict(tab.env))

    await _attach_display_workspaces([tab])
    return tab


_BULK_ARCHIVE_CONCURRENCY = 8


@router.post("/bulk-archive")
async def bulk_archive_tabs(
    req: BulkArchiveTabsRequest,
    current_user: User = Depends(get_current_user),
) -> dict[str, list[str]]:
    """Archive multiple manual tabs in one call while keeping full conversation history."""
    archived_ids: list[str] = []
    skipped_ids: list[str] = []
    seen: set[str] = set()
    ordered_entries: list[tuple[str, bool]] = []
    for raw_id in req.tab_ids:
        tab_id = str(raw_id or "").strip()
        if not tab_id or tab_id in seen:
            continue
        seen.add(tab_id)
        tab = ttyd_manager.get_tab(tab_id)
        if (
            tab is None
            or tab.archived
            or _is_subagent_tab(tab)
            or _is_internal_workspace_tab(tab)
            or _is_dot_execution_tab(tab_id)
        ):
            ordered_entries.append((tab_id, False))
        else:
            ordered_entries.append((tab_id, True))

    candidate_ids = [tab_id for tab_id, eligible in ordered_entries if eligible]
    outcome_by_id: dict[str, bool] = {}
    if candidate_ids:
        sem = asyncio.Semaphore(_BULK_ARCHIVE_CONCURRENCY)

        async def _archive_one(tid: str) -> tuple[str, bool]:
            async with sem:
                try:
                    archived = await ttyd_manager.archive_tab(tid)
                    return tid, archived is not None
                except Exception:
                    logger.exception("Failed to archive tab %s in bulk_archive_tabs", tid)
                    return tid, False

        with ttyd_manager.defer_state_save():
            results = await asyncio.gather(*(_archive_one(tid) for tid in candidate_ids))
            outcome_by_id = dict(results)

    for tab_id, eligible in ordered_entries:
        if eligible and outcome_by_id.get(tab_id, False):
            archived_ids.append(tab_id)
        else:
            skipped_ids.append(tab_id)
    return {"archived_ids": archived_ids, "skipped_ids": skipped_ids}


@router.post("/sweep-feishu-triage")
async def sweep_feishu_triage(
    req: Optional[SweepFeishuTriageRequest] = None,
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Auto-archive completed Feishu ``/ai`` & triage tabs idle past ``idle_hours``."""
    from ..services.feishu_triage_cleanup import (
        DEFAULT_FEISHU_TRIAGE_IDLE_HOURS,
        sweep_idle_feishu_triage_tabs,
    )

    idle_hours = req.idle_hours if req is not None else DEFAULT_FEISHU_TRIAGE_IDLE_HOURS
    dry_run = req.dry_run if req is not None else False
    if idle_hours < 0:
        raise HTTPException(status_code=400, detail="idle_hours must be >= 0")
    return await sweep_idle_feishu_triage_tabs(
        idle_hours=idle_hours,
        dry_run=dry_run,
        manager=workspace_manager,
    )


@router.get("/archived", response_model=List[TerminalTab])
async def list_archived_tabs(
    include_subagents: bool = Query(default=True),
    current_user: User = Depends(get_current_user),
) -> List[TerminalTab]:
    """List archived (soft-deleted) tabs, most recently archived first.

    Declared before ``GET /{tab_id}`` so "archived" is not captured as a tab id.
    """
    archived = ttyd_manager.list_archived_tabs()
    if not include_subagents:
        archived = [tab for tab in archived if not _is_subagent_tab(tab)]
    await _attach_display_workspaces(archived, probe_budget_seconds=0.5)
    return archived


@router.post("/{tab_id}/archive", response_model=TerminalTab)
async def archive_tab(
    tab_id: str,
    current_user: User = Depends(get_current_user),
) -> TerminalTab:
    """Archive a tab: release its runtime resources but keep its history.

    The tab is hidden from the default list and its agent is stopped, but the
    JSONL conversation log is retained so it can be restored later.
    """
    logger.info(f"Archiving tab {tab_id}, user={current_user.email}")
    async with _dot_tab_mutation_guard(tab_id):
        _reject_managed_chat_tab_mutation(tab_id)
        tab = await ttyd_manager.archive_tab(tab_id)
        if not tab:
            raise HTTPException(status_code=404, detail="Tab not found")
        last_seq = -1
        try:
            from ..services.agent_stream.store import AgentStreamStore

            summary = await AgentStreamStore(
                "terminal-tabs", f"terminal-tab-{tab_id}"
            ).stream_summary()
            if summary is not None:
                last_seq = summary.max_sequence
        except Exception:
            last_seq = -1
        try:
            await workspace_manager.close_initiator_tasks_for_archived_chat(
                tab_id, last_stream_sequence=last_seq
            )
        except Exception:
            logger.exception("Failed to settle initiator tasks for archived tab %s", tab_id)
        return tab


@router.post("/{tab_id}/unarchive", response_model=TerminalTab)
async def unarchive_tab(
    tab_id: str,
    current_user: User = Depends(get_current_user),
) -> TerminalTab:
    """Restore an archived tab and best-effort restart its runtime.

    Returns 404 if the tab is missing and 429 at the live tab limit.
    """
    logger.info(f"Unarchiving tab {tab_id}, user={current_user.email}")
    async with _dot_tab_mutation_guard(tab_id):
        _reject_managed_chat_tab_mutation(tab_id)
        try:
            tab = await ttyd_manager.unarchive_tab(tab_id)
        except TabLimitExceededError as exc:
            raise HTTPException(status_code=429, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not tab:
            raise HTTPException(status_code=404, detail="Tab not found")
        await _attach_display_workspaces([tab])
        return tab


async def _extract_chat_context_summary(tab: TerminalTab, *, max_chars: int = 3000) -> str:
    """Read a compact tail summary of recent turns from this Chat's stream store."""
    from ..services.agent_stream.store import AgentStreamStore
    from ..services.terminal_runtime.manager.status import tab_stream_identity

    ws_ns, sess_ns = tab_stream_identity(tab.id, tab.workspace_id, tab.managed_session_id)
    store = AgentStreamStore(ws_ns, sess_ns)
    try:
        page = await store.read_conversation_tail(limit=48, compact=True)
    except Exception:
        return ""
    lines: list[str] = []
    for event in page.events:
        if event.type == AgentStreamEventType.TURN_STARTED:
            text = str(event.payload.get("summary") or event.payload.get("text") or "").strip()
            if text:
                lines.append(f"User: {text[:600]}")
        elif event.type == AgentStreamEventType.TURN_COMPLETED:
            text = str(
                event.payload.get("final_text") or event.payload.get("assistant_text") or ""
            ).strip()
            if text:
                lines.append(f"Assistant: {text[:600]}")
        elif event.type == AgentStreamEventType.TEXT_DELTA:
            text = str(event.payload.get("text") or "").strip()
            if text and (not lines or not lines[-1].startswith("Assistant:")):
                lines.append(f"Assistant: {text[:600]}")
    if not lines:
        return ""
    summary = "\n".join(lines[-8:])
    return summary[-max_chars:]


@router.get("/{tab_id}/background-tasks")
async def list_tab_background_tasks(
    tab_id: str,
    current_user: User = Depends(get_current_user),
) -> list[dict[str, Any]]:
    """List workspace background tasks dispatched from ``tab_id``."""
    tab = ttyd_manager.get_tab(tab_id)
    if tab is None:
        raise HTTPException(status_code=404, detail="Tab not found")
    from ..services.subagent_task_lifecycle.predicates import is_task_pending_approval

    linked = [
        task
        for task in workspace_manager.tasks.values()
        if task.source is not None
        and task.source.tab_id == tab_id
        and task.execution_control != TaskExecutionControl.INITIATOR
    ]
    linked.sort(key=lambda t: t.updated_at, reverse=True)
    result: list[dict[str, Any]] = []
    for task in linked[:8]:
        ws = workspace_manager.workspaces.get(task.workspace_id)
        reports = [
            rep
            for rep in workspace_manager.reports.values()
            if rep.task_id == task.id and rep.workspace_id == task.workspace_id
        ]
        latest = max(reports, key=lambda r: r.created_at) if reports else None
        summary = (
            (task.latest_progress.summary if task.latest_progress else None)
            or (latest.summary_zh or latest.message_zh or latest.message if latest else None)
            or ""
        )
        result.append(
            {
                "id": task.id,
                "workspace_id": task.workspace_id,
                "workspace_name": ws.name if ws is not None else None,
                "title": task.title,
                "status": task.status.value,
                "execution_control": task.execution_control.value,
                "subagent_id": task.subagent_id,
                "pending_approval": is_task_pending_approval(task),
                "worktree_branch": task.worktree_branch,
                "cwd": task.worktree_path or task.cwd,
                "summary": " ".join(summary.split())[:220],
                "updated_at": task.updated_at.isoformat(),
            }
        )
    return result


@router.post("/{tab_id}/dispatch-background", status_code=201)
async def dispatch_tab_background_task(
    tab_id: str,
    req: DispatchBackgroundTaskRequest,
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """One-click in-chat dispatch: spawn an isolated workspace background task carrying chat context."""
    from ..services.workspace_identity import local_agent_cwd_allowed_for_workspace

    tab = ttyd_manager.get_tab(tab_id)
    if tab is None:
        raise HTTPException(status_code=404, detail="Tab not found")
    await _attach_display_workspaces([tab])

    effective_cwd = (req.cwd or tab.cwd or "").strip() or None
    target_ws_id = (req.workspace_id or tab.workspace_id or tab.display_workspace_id or "").strip()
    workspace = workspace_manager.workspaces.get(target_ws_id) if target_ws_id else None
    if workspace is None and effective_cwd:
        workspace = workspace_manager.find_workspace_for_local_path(effective_cwd)
    if workspace is None and effective_cwd and os.path.isdir(effective_cwd):
        try:
            workspace = workspace_manager.ensure_workspace(
                WorkspaceEnsure(path=effective_cwd, create_if_missing=True)
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Cannot resolve workspace: {exc}") from exc
    if workspace is None:
        raise HTTPException(
            status_code=400,
            detail="无法自动匹配工作区，请先指定 workspace_id 或确保当前会话目录有效。",
        )

    context_summary = await _extract_chat_context_summary(tab)
    title = (req.title or "").strip() or f"{tab.name or 'Chat'} (后台任务)"
    instruction = (req.prompt or "").strip()
    prompt_parts = []
    if instruction:
        prompt_parts.append(instruction)
    else:
        prompt_parts.append(f"继续推进会话「{tab.name or tab.id}」中的任务并交付可验证结果。")
    if context_summary:
        prompt_parts.append(
            f"\n---\n来自原对话「{tab.name or tab.id}」的近期上下文摘要：\n{context_summary}"
        )
    full_prompt = "\n".join(prompt_parts)

    task_cwd: Optional[str] = None
    if (
        effective_cwd
        and workspace.target == ExecutionTarget.LOCAL
        and local_agent_cwd_allowed_for_workspace(
            workspace.path, effective_cwd, member_paths=workspace.member_paths
        )
    ):
        task_cwd = effective_cwd

    agent_type = (
        tab.agent_type
        if tab.agent_type
        in {
            AgentType.CLAUDE,
            AgentType.CODEX,
            AgentType.CURSOR,
            AgentType.MASO,
            AgentType.ANTIGRAVITY,
        }
        else AgentType.CODEX
    )
    payload = WorkspaceTaskCreate(
        title=title[:200],
        prompt=full_prompt,
        agent_type=agent_type,
        session_kind=SessionKind.CHAT,
        task_mode=WorkspaceTaskMode(req.task_mode),
        execution_control=TaskExecutionControl.WORKSPACE,
        source=TaskSourceReference(kind="chat", tab_id=tab.id),
        cwd=task_cwd,
    )
    actor_key = hashlib.sha256(
        json.dumps(
            {"user": current_user.open_id, "oauth_app": settings.feishu_app_id or ""},
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    try:
        task, _ = await workspace_manager.register_task(
            workspace.id,
            payload,
            actor_key,
            fingerprint_payload=payload,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    started = False
    if os.environ.get("CLAUDE_HUB_SAFE_PREVIEW") != "1":
        try:
            task = await workspace_manager.start_task(task.id, StartTaskRequest())
            started = True
        except Exception:
            logger.warning(
                "Background task %s registered from tab %s but auto-start deferred",
                task.id,
                tab.id,
                exc_info=True,
            )

    return {
        "task": task.model_dump(mode="json"),
        "workspace_id": workspace.id,
        "workspace_name": workspace.name,
        "started": started,
    }


@router.post("/{tab_id}/view", response_model=TerminalTab)
async def mark_tab_viewed(
    tab_id: str,
    current_user: User = Depends(get_current_user),
) -> TerminalTab:
    """Mark a tab as viewed (clears its unread flag)."""
    if not ttyd_manager.mark_tab_viewed(tab_id):
        raise HTTPException(status_code=404, detail="Tab not found")
    tab = ttyd_manager.get_tab(tab_id)
    if not tab:
        raise HTTPException(status_code=404, detail="Tab not found")
    tab.is_unread = False
    return tab


@router.get("/{tab_id}", response_model=TerminalTab)
async def get_tab(
    tab_id: str,
    current_user: User = Depends(get_current_user),
) -> TerminalTab:
    """Get a terminal tab by ID."""
    tab = ttyd_manager.get_tab(tab_id)
    if not tab:
        raise HTTPException(status_code=404, detail="Tab not found")
    process = ttyd_manager.processes.get(tab_id)
    if process is not None:
        tab.is_unread = await ttyd_manager.compute_tab_unread(process)
    await _attach_display_workspaces([tab])
    return tab


@router.put("/{tab_id}", response_model=TerminalTab)
async def update_tab(
    tab_id: str,
    tab_update: TerminalTabUpdate,
    current_user: User = Depends(get_current_user),
) -> TerminalTab:
    """Update a terminal tab."""
    async with _dot_tab_mutation_guard(tab_id):
        _reject_managed_chat_tab_mutation(tab_id)
        if tab_update.agent_type is not None or tab_update.env is not None:
            _reject_dot_execution_mutation(tab_id)
        try:
            tab = await ttyd_manager.update_tab(
                tab_id,
                tab_update.name,
                tab_update.shell,
                tab_update.cwd,
                tab_update.solo_mode,
                tab_update.agent_type,
                tab_update.target,
                tab_update.remote_profile_id,
                tab_update.remote_cwd,
                tab_update.remote_reconnect,
                tab_update.env,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not tab:
            raise HTTPException(status_code=404, detail="Tab not found")
        await _attach_display_workspaces([tab])
        return tab


@router.delete("/{tab_id}", status_code=204)
async def delete_tab(
    tab_id: str,
    current_user: User = Depends(get_current_user),
) -> None:
    """Delete a terminal tab."""
    async with _dot_tab_mutation_guard(tab_id):
        _reject_managed_chat_tab_mutation(tab_id)
        try:
            success = await ttyd_manager.delete_tab(tab_id)
        except (TabCleanupPendingError, TabStateError) as exc:
            raise HTTPException(
                status_code=503, detail=str(exc), headers={"Retry-After": "5"}
            ) from exc
        if not success:
            raise HTTPException(status_code=404, detail="Tab not found")
        try:
            chat_sidebar_preferences.get_store().remove_tab(tab_id)
        except OSError:
            # The destructive operation already succeeded. A stale preference is
            # filtered from every API response, so do not misreport the deletion
            # as failed solely because best-effort preference cleanup could not be
            # persisted.
            logger.exception("Failed to remove deleted tab %s from Chat pins", tab_id)
