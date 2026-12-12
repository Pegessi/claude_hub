import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from typing import AsyncIterator, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from ..auth.dependencies import get_current_user
from ..models import (
    ExecutionTarget,
    ManagedSession,
    SessionKind,
    SwitchEnvRequest,
    TerminalAgentStatus,
    TerminalTab,
    TerminalTabCreate,
    TerminalTabUpdate,
    User,
)
from ..models.schema_domains.terminal import ChatLink, ChatLinkPreference
from ..services import chat_sidebar_preferences, ttyd_manager, workspace_manager
from ..services.agent_stream.maso_http import MasoServiceUnavailable
from ..services.agent_stream.providers.spec import all_specs
from ..services.chat_links import (
    ChatLinks,
    ChatProjectChoice,
    ProjectActivity,
    read_project_activity,
)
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


class ForkTabRequest(BaseModel):
    """Body for forking a tab from a specific turn.

    ``turn_id`` names the provider turn directly. A client that only holds the
    newest slice of a long transcript cannot compute a conversation-wide
    ordinal, so the Hub resolves it from the durable stream instead of slicing
    at a tail-local index.
    """

    ordinal: int
    turn_id: Optional[str] = None


def _is_subagent_tab(tab: TerminalTab) -> bool:
    return bool(tab.subagent_id or tab.parent_tab_id)


async def _attach_project_links(tabs: list[TerminalTab]) -> None:
    """Ship the projection alongside the existing sidebar refresh, not a second poll."""
    if not any(tab.session_kind == SessionKind.CHAT and not _is_subagent_tab(tab) for tab in tabs):
        return
    try:
        links = await ChatLinks.current()
        for tab in tabs:
            process = links.tabs.get(tab.id)
            if process and (not process.archived or process.chat_link.mode == "manual"):
                tab.project_link = links.resolve(process)
    except Exception:
        # An unavailable auxiliary index must not hide the user's original tabs.
        logger.warning("Chat project index unavailable", exc_info=True)


@router.get("", response_model=List[TerminalTab])
async def list_tabs(
    include_subagents: bool = Query(default=True),
    current_user: User = Depends(get_current_user),
) -> List[TerminalTab]:
    """List all terminal tabs."""
    tabs = ttyd_manager.list_tabs()
    if not include_subagents:
        tabs = [tab for tab in tabs if not _is_subagent_tab(tab)]
    # Attach the unread flag (computed from the event stream) so the sidebar
    # can highlight tabs with unread completed turns.
    processes = [
        process for tab in tabs if (process := ttyd_manager.processes.get(tab.id)) is not None
    ]
    unread_by_id = await ttyd_manager.compute_tabs_unread(processes)
    await _attach_project_links(tabs)
    for tab in tabs:
        if tab.id in unread_by_id:
            tab.is_unread = unread_by_id[tab.id]
    return tabs


@router.get("/chat-projects")
async def list_chat_projects(
    current_user: User = Depends(get_current_user),
) -> list[ChatProjectChoice]:
    """Options for the Chat picker, without loading the Task board or Workspace env."""
    return (await ChatLinks.current()).choices()


@router.get("/project-activity")
async def project_activity(
    workspace_id: str, current_user: User = Depends(get_current_user)
) -> list[ProjectActivity]:
    """A bounded read-only handoff for the maintenance Resident."""
    links = await ChatLinks.current()
    if workspace_id not in links.workspaces:
        raise HTTPException(status_code=404, detail="Local Workspace not found")
    sources = links.activity_sources(workspace_id)
    if not sources:
        return []
    rows = await asyncio.to_thread(read_project_activity, sources)
    current = (await ChatLinks.current()).activity_sources(workspace_id)
    allowed = {tab_id for _, tab_id, _ in set(current).intersection(sources)}
    return [row for row in rows if row.tab_id in allowed]


@router.put("/{tab_id}/chat-link")
async def update_chat_link(
    tab_id: str,
    preference: ChatLinkPreference,
    current_user: User = Depends(get_current_user),
) -> ChatLink:
    links = await ChatLinks.current()
    tab = links.tabs.get(tab_id)
    if not tab or (tab.archived and (preference.mode != "off" or tab.chat_link.mode != "manual")):
        raise HTTPException(status_code=404, detail="Active Chat not found")
    if preference.mode == "manual":
        if preference.workspace_id not in links.workspaces:
            raise HTTPException(status_code=404, detail="Local Workspace not found")
    elif preference.workspace_id:
        raise HTTPException(status_code=422, detail="Only manual links take a Workspace")
    try:
        ttyd_manager.set_chat_link(tab_id, preference)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (OSError, TabStateError) as exc:
        raise HTTPException(status_code=503, detail="Cannot persist Chat link") from exc
    return ChatLinks(ttyd_manager, links.workspaces, links.private).resolve(tab)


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
    if tab.chat_link:
        if tab.session_kind != SessionKind.CHAT or tab.chat_link.mode != "manual":
            raise HTTPException(status_code=422, detail="A project link requires a direct Chat")
        workspace = workspace_manager.workspaces.get(tab.chat_link.workspace_id or "")
        if not workspace or workspace.target != ExecutionTarget.LOCAL:
            raise HTTPException(status_code=404, detail="Local Workspace not found")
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
            chat_link=tab.chat_link,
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
        await _attach_project_links([created])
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
    await _attach_project_links([tab])
    return tab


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
    reached.
    """
    logger.info(f"Forking tab {tab_id} at ordinal {req.ordinal}, user={current_user.email}")
    _reject_managed_chat_tab_mutation(tab_id)
    try:
        tab = await ttyd_manager.fork_tab(tab_id, req.ordinal, req.turn_id)
    except TabLimitExceededError as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not tab:
        raise HTTPException(status_code=404, detail="Tab not found")
    await _attach_project_links([tab])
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

    await _attach_project_links([tab])
    return tab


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
    await _attach_project_links(archived)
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
        await _attach_project_links([tab])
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
        await _attach_project_links([tab])
        return tab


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
    await _attach_project_links([tab])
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
    await _attach_project_links([tab])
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
        await _attach_project_links([tab])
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
