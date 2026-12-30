"""REST API for Dot, the persistent personal agent (see ``docs/DOT.md``)."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
from typing import Annotated, Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..auth.dependencies import get_current_user
from ..config import settings
from ..models.schemas import User
from ..services.dot import Card, DotService, get_dot_service
from ..services.dot.events_gateway import receive_external_event
from ..services.dot.service import DelegateNotStarted, LessonNotFound
from ..services.dot.store import LESSON_RULE_LIMIT
from ..services.feishu_ai_poller import get_feishu_ai_poller
from ..services.feishu_realtime_settings import write_realtime_enabled
from ..services.ttyd_manager import TabLimitExceededError
from ..services.workspace_manager._task_execution import TaskExecutionConflict

router = APIRouter(prefix="/api/dot", tags=["dot"])

CardKind = Literal["user", "work", "knowledge", "concept"]


class CardWrite(BaseModel):
    model_config = {"extra": "forbid"}

    id: Optional[str] = Field(default=None, max_length=128)
    kind: CardKind = "knowledge"
    title: str = Field(min_length=1, max_length=300)
    summary: str = Field(default="", max_length=1000)
    body: str = Field(default="", max_length=200_000)
    tags: List[str] = Field(default_factory=list, max_length=32)
    importance: int = Field(default=2, ge=1, le=5)
    links: List[str] = Field(default_factory=list, max_length=64)
    files: List[str] = Field(default_factory=list, max_length=32)
    source: str = Field(default="", max_length=500)
    scope: str = Field(default="contextual", max_length=256)
    shared_with_workers: bool = False
    supersedes: Optional[str] = Field(default=None, max_length=128)


class SetupRequest(BaseModel):
    """Provider launch env for Dot's Chat tab, like a normal new Chat."""

    model_config = {"extra": "forbid"}

    env: Optional[Dict[str, str]] = None
    env_preset: Optional[str] = Field(default=None, max_length=200)


class ExecutionUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    agent_type: Literal["claude", "codex", "cursor", "antigravity", "traex", "maso"]
    # Full replacement is required: another provider never inherits old credentials.
    env: Dict[str, str]


class FileUpload(BaseModel):
    model_config = {"extra": "forbid"}

    filename: str = Field(min_length=1, max_length=255)
    data_base64: str


class FocusCreate(BaseModel):
    model_config = {"extra": "forbid"}

    title: str = Field(min_length=1, max_length=300)
    why: str = Field(default="", max_length=1000)
    priority: int = Field(default=3, ge=1, le=5)
    steps: Optional[List[Dict[str, str]]] = None
    waiting_on: Optional[Literal["user", "agent"]] = None
    remind_count: int = Field(default=0, ge=0)


class FocusUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    title: Optional[str] = Field(default=None, min_length=1, max_length=300)
    why: Optional[str] = Field(default=None, max_length=1000)
    priority: Optional[int] = Field(default=None, ge=1, le=5)
    status: Optional[Literal["active", "done", "dropped"]] = None
    steps: Optional[List[Dict[str, str]]] = None
    waiting_on: Optional[Literal["user", "agent", ""]] = None
    remind_count: Optional[int] = Field(default=None, ge=0)


class DelegateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    workspace_id: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=300)
    goal: str = Field(min_length=1, max_length=8000)
    # One verifiable check per item; the worker answers each by number.
    done_when: List[Annotated[str, Field(min_length=1, max_length=1000)]] = Field(
        min_length=1, max_length=20
    )
    output: str = Field(default="", max_length=4000)
    context: str = Field(default="", max_length=20_000)
    out_of_scope: str = Field(default="", max_length=4000)
    constraints: str = Field(default="", max_length=4000)
    agent_type: Optional[Literal["codex", "claude", "cursor", "traex", "maso", "antigravity"]] = (
        None
    )
    task_mode: Optional[Literal["direct", "reviewed", "autonomous", "subagent"]] = None
    model: Optional[str] = Field(default=None, min_length=1, max_length=256)
    effort: Optional[str] = Field(default=None, min_length=1, max_length=32)
    fast: Optional[bool] = None
    env_preset: Optional[str] = Field(default=None, min_length=1, max_length=200)
    recipe: Optional[
        Literal["standard", "triage_diagnose", "spec_implement_review", "eval_and_report"]
    ] = None
    demand_id: Optional[str] = Field(default=None, min_length=1, max_length=256)
    ephemeral: Optional[bool] = None
    start: bool = True
    request_key: Optional[str] = Field(default=None, min_length=1, max_length=128)
    stall_hours: Optional[float] = Field(default=None, gt=0, le=720)
    # An existing agent session to run it in (its agent type wins).
    session_id: Optional[str] = Field(default=None, min_length=1, max_length=256)
    # Read-only investigation: no worktree/edits; triage-style subagent defaults.
    readonly: bool = False
    # Override auto-acceptance on blind-review pass (None = default smart policy).
    auto_accept_on_pass: Optional[bool] = None
    # One line on why this model/directory/mode was chosen.
    why: str = Field(default="", max_length=500)
    # Send even when the brief check has warnings.
    confirm: bool = False


class ReviewRequest(BaseModel):
    model_config = {"extra": "forbid"}

    verdict: Literal["ok", "redo", "skip"]
    cause: Optional[Literal["brief", "env", "worker", "change"]] = None
    note: str = Field(default="", max_length=2000)
    lesson: str = Field(default="", max_length=LESSON_RULE_LIMIT)
    lesson_id: Optional[str] = Field(default=None, min_length=1, max_length=64)


class LessonWrite(BaseModel):
    model_config = {"extra": "forbid"}

    rule: str = Field(min_length=1, max_length=LESSON_RULE_LIMIT)


class LessonMerge(BaseModel):
    model_config = {"extra": "forbid"}

    keep: str = Field(min_length=1, max_length=64)
    others: List[str] = Field(min_length=1, max_length=20)


class WatchRequest(BaseModel):
    model_config = {"extra": "forbid"}

    stall_hours: Optional[float] = Field(default=None, gt=0, le=720)


class NotifyRequest(BaseModel):
    question_ref: Optional[str] = Field(default=None, min_length=1, max_length=64)
    model_config = {"extra": "forbid"}

    text: str = Field(default="", max_length=2000)
    title: Optional[str] = Field(default=None, max_length=80)
    tone: Literal["done", "failed", "decision", "info"] = "info"


class IdentityUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    name: Optional[str] = Field(default=None, max_length=200)
    avatar: Optional[str] = Field(default=None, max_length=64)


class AvatarUpload(BaseModel):
    model_config = {"extra": "forbid"}

    data_base64: str = Field(max_length=3_000_000)


class InboxAck(BaseModel):
    model_config = {"extra": "forbid"}

    ids: Optional[List[str]] = None


class ScoutRunRequest(BaseModel):
    model_config = {"extra": "forbid"}

    # Dry run is the safe default: it never sends a Feishu notice.
    dry_run: bool = True


def _service() -> DotService:
    return get_dot_service()


async def _commit(service: DotService, message: str) -> None:
    await asyncio.to_thread(service.store.commit, message)


def _actor_key(user: User) -> str:
    return hashlib.sha256(
        json.dumps(
            {"user": user.open_id, "oauth_app": settings.feishu_app_id or ""},
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()


def _decode_base64(text: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="data_base64 is not valid base64") from None


@router.get("/status")
async def dot_status(current_user: User = Depends(get_current_user)) -> dict[str, Any]:
    return _service().status()


@router.post("/setup")
async def dot_setup(
    payload: Optional[SetupRequest] = None,
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Create the memory home, the Dot Chat tab and its schedules (idempotent)."""
    from ..models.schemas import SwitchEnvRequest
    from ..services.dot.execution import DotExecutionConflict, recover_execution_locked
    from ..services.env_preset_resolver import merge_env_with_preset
    from .tabs import _switch_tab_env_locked

    service = _service()
    try:
        env = merge_env_with_preset(
            preset=payload.env_preset if payload else None,
            explicit_env=dict(payload.env or {}) if payload else {},
        )
        tab_id = await service.ensure_tab(env=env)
        async with service.setup_lock():
            await recover_execution_locked(service)
            if service.tab_id() == tab_id and service.env_seed_needed(env):
                # Use the tab switcher's runtime handoff, but retain setup's
                # ownership lock so a replacement cannot adopt this env.
                await _switch_tab_env_locked(
                    tab_id,
                    SwitchEnvRequest(env=env),
                    current_user,
                    allow_dot_setup=True,
                )
    except DotExecutionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except TabLimitExceededError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from None
    except RuntimeError as exc:
        # Includes MASO availability and tab startup timeouts, as on /execution.
        raise HTTPException(status_code=503, detail=str(exc)) from None
    return service.status()


@router.get("/execution")
async def dot_execution(
    response: Response, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    from ..services.dot.execution import execution_view

    response.headers["Cache-Control"] = "no-store"
    return execution_view(_service())


@router.put("/execution")
async def dot_update_execution(
    payload: ExecutionUpdate,
    response: Response,
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    from ..models.schemas import AgentType
    from ..services.agent_stream.maso_http import MasoServiceUnavailable
    from ..services.dot.execution import DotExecutionConflict, switch_execution
    from ..services.ttyd_manager import TabStartupTimeoutError

    response.headers["Cache-Control"] = "no-store"
    try:
        return await switch_execution(
            _service(),
            expected_revision=payload.expected_revision,
            agent_type=AgentType(payload.agent_type),
            env=payload.env,
        )
    except DotExecutionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except TabLimitExceededError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from None
    except (MasoServiceUnavailable, TabStartupTimeoutError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@router.get("/identity")
async def dot_identity(
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    return _service().store.read_identity()


@router.patch("/identity")
async def dot_update_identity(
    payload: IdentityUpdate, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    try:
        return await _service().update_identity(name=payload.name, avatar=payload.avatar)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post("/identity/avatar")
async def dot_upload_avatar(
    payload: AvatarUpload, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    data = _decode_base64(payload.data_base64)
    service = _service()
    try:
        path = service.store.store_avatar(data)
        return await service.update_identity(avatar_image=path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.delete("/identity/avatar")
async def dot_clear_avatar(
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    return await _service().update_identity(avatar_image="")


@router.post("/rotate")
async def dot_rotate(current_user: User = Depends(get_current_user)) -> dict[str, Any]:
    _service().request_rotation()
    return {"rotate_requested": True}


@router.post("/notify")
async def dot_notify(
    payload: NotifyRequest, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    if payload.question_ref:
        from ..services.agent_stream.question_answers import answers
        from .routes.feishu_bot.card_actions import mirror_question

        q = answers.inbox().questions.get(payload.question_ref)
        if q is None or q.tab_id != _service().tab_id():
            raise HTTPException(404, "Question not found in current Dot Chat")
        return {
            "sent": await mirror_question(q, remirror=True),
            "question_ref": q.question_ref,
        }
    if not payload.text.strip():
        raise HTTPException(status_code=422, detail="text is empty")
    result = await _service().notify(payload.text, title=payload.title, tone=payload.tone)
    if result == "sent":
        return {"sent": True}
    if result == "repeat":
        return {
            "sent": False,
            "reason": "The same text was sent in the last 30 minutes; add what differs.",
        }
    return {
        "sent": False,
        "reason": "No Feishu bot is bound to the Dot Chat, or Feishu refused the message.",
    }


@router.get("/health")
async def dot_health(current_user: User = Depends(get_current_user)) -> dict[str, Any]:
    return await asyncio.to_thread(_service().health)


@router.get("/patrol")
async def dot_patrol_status(
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    from .patrol import demand_patrol_service

    service = _service()
    status = await demand_patrol_service.status()
    status["realtime"] = await dot_patrol_realtime_status(current_user)
    status["obligations"] = await service.patrol_obligations()
    return status


@router.get("/patrol/obligations")
async def dot_patrol_obligations(
    advance_reminders: bool = False,
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    return await _service().patrol_obligations(advance_reminders=advance_reminders)


@router.get("/patrol/realtime")
async def dot_patrol_realtime_status(
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    return await asyncio.to_thread(get_feishu_ai_poller().realtime_status)


@router.patch("/patrol")
async def dot_patrol_update(
    changes: dict[str, Any],
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    from pydantic import ValidationError

    from .patrol import demand_patrol_service

    realtime_requested = "realtime_enabled" in changes
    realtime_enabled = changes.pop("realtime_enabled", None)
    if realtime_requested and not isinstance(realtime_enabled, bool):
        raise HTTPException(422, "realtime_enabled must be a boolean")
    if realtime_requested and changes:
        raise HTTPException(
            422, "Update realtime_enabled separately from scheduled patrol settings"
        )
    try:
        if not realtime_requested:
            result = (await demand_patrol_service.configure(changes)).model_dump(mode="json")
        else:
            result = (await demand_patrol_service.status())["config"]
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_context=False, include_input=False)) from exc
    if isinstance(realtime_enabled, bool):
        try:
            await asyncio.to_thread(write_realtime_enabled, realtime_enabled)
        except (OSError, ValueError) as exc:
            raise HTTPException(500, "Could not save Feishu realtime settings") from exc
        result["realtime"] = await dot_patrol_realtime_status(current_user)
    return result


# ── memory ──────────────────────────────────────────────────────────────


@router.get("/recall")
async def dot_recall(
    q: str = Query(..., min_length=1, max_length=2000),
    kind: Optional[CardKind] = None,
    limit: int = Query(default=8, ge=1, le=50),
    include_archived: bool = False,
    current_user: User = Depends(get_current_user),
) -> List[dict[str, Any]]:
    hits = await asyncio.to_thread(
        _service().index.search,
        q,
        kind=kind,
        limit=limit,
        include_archived=include_archived,
    )
    return [hit.__dict__ for hit in hits]


@router.get("/cards")
async def dot_list_cards(
    kind: Optional[CardKind] = None,
    include_archived: bool = False,
    current_user: User = Depends(get_current_user),
) -> List[dict[str, Any]]:
    cards = _service().store.list_cards(kind, include_archived=include_archived)
    cards.sort(key=lambda card: card.updated, reverse=True)
    return [card.to_dict(with_body=False) for card in cards]


@router.get("/cards/{card_id}")
async def dot_get_card(
    card_id: str, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    card = _service().store.get_card(card_id)
    if card is None:
        raise HTTPException(status_code=404, detail="Card not found")
    return card.to_dict()


@router.post("/cards")
async def dot_save_card(
    payload: CardWrite, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    service = _service()
    card_id = (payload.id or "").strip()
    existing = service.store.get_card(card_id) if card_id else None
    if card_id and existing is None:
        raise HTTPException(status_code=404, detail="Card not found")
    # Only new links and files are checked: one whose target was deleted since
    # must not lock the card against every later edit.
    for link in payload.links:
        if existing and link in existing.links:
            continue
        if service.store.get_card(link) is None:
            raise HTTPException(status_code=400, detail=f"Linked card not found: {link}")
    for path in payload.files:
        if existing and path in existing.files:
            continue
        if service.store.resolve_home_path(path) is None:
            raise HTTPException(status_code=400, detail=f"File not found in Dot home: {path}")
    supersedes_id = (payload.supersedes or "").strip()
    if supersedes_id and service.store.get_card(supersedes_id) is None:
        raise HTTPException(status_code=400, detail=f"Superseded card not found: {supersedes_id}")
    card = Card(
        id=card_id,
        kind=payload.kind,
        title=payload.title,
        summary=payload.summary.strip(),
        body=payload.body,
        tags=[tag.strip() for tag in payload.tags if tag.strip()],
        importance=payload.importance,
        links=payload.links,
        files=payload.files,
        source=payload.source,
        scope=payload.scope.strip() or "contextual",
        shared_with_workers=payload.shared_with_workers,
        superseded_by=existing.superseded_by if existing else "",
        created=existing.created if existing else "",
        # An update keeps the card archived; it is not a way to bring it back.
        archived=existing.archived if existing else False,
    )
    try:
        saved = service.store.save_card(card)
        if supersedes_id and supersedes_id != saved.id:
            service.store.supersede_card(supersedes_id, saved.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    similar = await asyncio.to_thread(service.index.find_similar_cards, saved)
    await _commit(service, f"dot: {'update' if existing else 'remember'} {saved.id}")
    out = saved.to_dict()
    if similar:
        out["similar_cards"] = similar
    return out


@router.delete("/cards/{card_id}")
async def dot_forget_card(
    card_id: str,
    hard: bool = False,
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    service = _service()
    if hard:
        if not service.store.delete_card(card_id):
            raise HTTPException(status_code=404, detail="Card not found")
    elif service.store.archive_card(card_id) is None:
        raise HTTPException(status_code=404, detail="Card not found")
    await _commit(service, f"dot: {'delete' if hard else 'archive'} {card_id}")
    return {"id": card_id, "deleted": hard, "archived": not hard}


@router.post("/files")
async def dot_upload_file(
    payload: FileUpload, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    data = _decode_base64(payload.data_base64)
    service = _service()
    try:
        path = service.store.store_file(data, payload.filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"path": path, "bytes": len(data)}


_INLINE_FILE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


@router.get("/files/{relative_path:path}")
async def dot_get_file(
    relative_path: str, current_user: User = Depends(get_current_user)
) -> FileResponse:
    service = _service()
    path = service.store.resolve_file(f"files/{relative_path}")
    if path is None:
        raise HTTPException(status_code=404, detail="File not found")
    media_type = service.store.guess_mime(path)
    # Only raster images render inline; anything else (HTML, SVG, ...) is a
    # download, so a stored file can never run script on the Hub origin.
    inline = media_type in _INLINE_FILE_TYPES
    return FileResponse(
        path,
        media_type=media_type if inline else "application/octet-stream",
        filename=path.name,
        content_disposition_type="inline" if inline else "attachment",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/journal")
async def dot_journal(
    day: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    store = _service().store
    days = store.journal_days()
    chosen = day or (days[-1] if days else None)
    text = ""
    if chosen:
        try:
            # A write cut off mid-character must not hide the whole day.
            text = store.journal_path(chosen).read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
    return {"days": days, "day": chosen, "text": text}


# ── focus / work / inbox ────────────────────────────────────────────────


@router.get("/focus")
async def dot_list_focus(
    include_all: bool = Query(default=False, alias="all"),
    current_user: User = Depends(get_current_user),
) -> List[dict[str, Any]]:
    return _service().store.list_focus(include_closed=include_all)


@router.post("/focus")
async def dot_add_focus(
    payload: FocusCreate, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    if not payload.title.strip():
        raise HTTPException(status_code=400, detail="title is required")
    service = _service()
    try:
        item = service.store.add_focus(
            payload.title,
            payload.why,
            payload.priority,
            steps=payload.steps,
            waiting_on=payload.waiting_on,
            remind_count=payload.remind_count,
        )
    except ValueError as exc:
        # The only other refusal is a full focus list.
        status_code = 409 if "full" in str(exc) else 400
        raise HTTPException(status_code=status_code, detail=str(exc)) from None
    await _commit(service, f"dot: focus + {item['id']}")
    return item


@router.patch("/focus/{focus_id}")
async def dot_update_focus(
    focus_id: str, payload: FocusUpdate, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    service = _service()
    changes = payload.model_dump(exclude_none=True)
    if "waiting_on" in payload.model_fields_set and payload.waiting_on in (None, ""):
        changes["waiting_on"] = None
    try:
        item = service.store.update_focus(focus_id, **changes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if item is None:
        raise HTTPException(status_code=404, detail="Focus item not found")
    await _commit(service, f"dot: focus ~ {focus_id}")
    return item


@router.get("/work")
async def dot_list_work(
    include_all: bool = Query(default=False, alias="all"),
    current_user: User = Depends(get_current_user),
) -> List[dict[str, Any]]:
    return _service().store.list_work(include_closed=include_all)


@router.post("/delegate")
async def dot_delegate(
    payload: DelegateRequest, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    try:
        return await _service().delegate(**payload.model_dump(), actor_key=_actor_key(current_user))
    except DelegateNotStarted as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except TaskExecutionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except KeyError:
        raise HTTPException(status_code=404, detail="Workspace not found") from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "invalid_delegate") from None


@router.post("/work/{task_id}/review")
async def dot_review(
    task_id: str, payload: ReviewRequest, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    try:
        return await _service().review(task_id, **payload.model_dump())
    except LessonNotFound as exc:
        raise HTTPException(status_code=404, detail=f"Lesson not found: {exc.args[0]}") from None
    except KeyError:
        raise HTTPException(status_code=404, detail="Dot is not tracking this task") from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


# ── lessons ─────────────────────────────────────────────────────────────


@router.get("/lessons")
async def dot_lessons(
    include_all: bool = Query(default=False, alias="all"),
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    service = _service()
    return {
        "lessons": service.lessons(include_dropped=include_all),
        "stats": service.review_stats(),
    }


@router.post("/lessons")
async def dot_add_lesson(
    payload: LessonWrite, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    service = _service()
    try:
        lesson = service.store.add_lesson(payload.rule)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    await _commit(service, f"dot: lesson + {lesson['id']}")
    return lesson


@router.patch("/lessons/{lesson_id}")
async def dot_edit_lesson(
    lesson_id: str, payload: LessonWrite, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    service = _service()
    try:
        lesson = service.store.update_lesson(lesson_id, rule=payload.rule)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if lesson is None:
        raise HTTPException(status_code=404, detail="Lesson not found")
    await _commit(service, f"dot: lesson ~ {lesson_id}")
    return lesson


@router.delete("/lessons/{lesson_id}")
async def dot_drop_lesson(
    lesson_id: str, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    service = _service()
    lesson = service.store.update_lesson(lesson_id, dropped=True)
    if lesson is None:
        raise HTTPException(status_code=404, detail="Lesson not found")
    await _commit(service, f"dot: lesson - {lesson_id}")
    return lesson


@router.post("/lessons/merge")
async def dot_merge_lessons(
    payload: LessonMerge, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    service = _service()
    try:
        lesson = service.store.merge_lessons(payload.keep, payload.others)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Lesson not found: {exc.args[0]}") from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    await _commit(service, f"dot: merge lessons into {payload.keep}")
    return lesson


@router.post("/work/{task_id}/watch")
async def dot_watch(
    task_id: str,
    payload: Optional[WatchRequest] = None,
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    try:
        return await _service().watch(task_id, stall_hours=payload.stall_hours if payload else None)
    except KeyError:
        raise HTTPException(status_code=404, detail="Task not found") from None
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.post("/work/{task_id}/unwatch")
async def dot_unwatch(
    task_id: str, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    item = await _service().unwatch(task_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Dot is not tracking this task")
    return item


@router.post("/events", status_code=202)
async def dot_events(request: Request) -> dict[str, str]:
    return await receive_external_event(request, _service())


@router.get("/inbox")
async def dot_inbox(
    include_all: bool = Query(default=False, alias="all"),
    current_user: User = Depends(get_current_user),
) -> List[dict[str, Any]]:
    return _service().visible_inbox(unread_only=not include_all)


@router.post("/inbox/ack")
async def dot_inbox_ack(
    payload: InboxAck, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    return {"acked": _service().store.mark_inbox_read(payload.ids)}


# ── scouting ────────────────────────────────────────────────────────────


@router.get("/scout/profile")
async def dot_scout_profile(
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Refresh and return the interest radar. No model call and no notification."""
    from ..services.dot.scouting import INTEREST_LINE_LABELS, ScoutingEngine

    engine = ScoutingEngine()
    profile = await asyncio.to_thread(engine.refresh_profile, _service().store)
    return {
        "profile": profile.to_dict(),
        "line_labels": dict(INTEREST_LINE_LABELS),
        "runs": engine.store.list_runs()[-10:],
    }


@router.post("/scout/run")
async def dot_scout_run(
    payload: ScoutRunRequest, current_user: User = Depends(get_current_user)
) -> dict[str, Any]:
    """Run the two-stage funnel. ``dry_run`` defaults to True and never notifies."""
    from ..services.dot.scouting import ScoutingEngine

    engine = ScoutingEngine()
    result = await engine.run(_service().store, dry_run=payload.dry_run)
    return result.to_dict()


__all__ = ["router"]
