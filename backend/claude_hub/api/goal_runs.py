"""Authenticated lifecycle API for direct Chat Goals."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException, status

from ..auth.dependencies import get_current_user
from ..models import (
    AgentType,
    ChatMode,
    GoalMutationRequest,
    GoalRun,
    GoalRunCreate,
    SessionKind,
    StreamModelOption,
    User,
)
from ..models.chat_image import ChatImageAttachment
from ..models.goal_run import GoalObjectiveUpdate
from ..models.schema_domains.runtime import REASONING_EFFORTS
from ..services.cross_review_settings import (
    CrossReviewSettings,
    CrossReviewSettingsPatch,
    patch_cross_review_settings,
    read_cross_review_settings,
    write_cross_review_settings,
)
from ..services.cross_reviewer import read_cached_quota_map
from ..services.goal_run import (
    GoalPolicyError,
    configure_goal_dispatch,
    get_goal_admission_lock,
    get_goal_manager,
)
from ..services.goal_run.images import goal_image_input, pending_goal_images
from ..services.goal_run.native import NativeGoalError
from ..services.maso_discovery import discover_maso_service
from ..services.ttyd_manager import ttyd_manager
from .routes.goal_provider import resolve_goal_provider

router = APIRouter(tags=["goals"])


_CATALOG_PROVIDERS = ("maso", "codex", "claude", "cursor", "traex", "antigravity")


async def _catalog_model_options(provider: str) -> tuple[list[StreamModelOption], str | None]:
    from ..services.agent_stream.native import (
        _codex_model_options,
        _group_cursor_model_options,
        _static_options,
        model_catalog_for,
    )

    fallback = await asyncio.to_thread(_static_options, provider)
    if provider == "cursor":
        fallback = _group_cursor_model_options(fallback)
    default_fallback = fallback[0].id if fallback else None
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS") != "1"
    ):
        return fallback, default_fallback
    try:
        if provider == "maso":
            _, options, default_model = await asyncio.wait_for(
                discover_maso_service({}), timeout=1.5
            )
            resolved_opts = options or fallback
            return resolved_opts, default_model or (resolved_opts[0].id if resolved_opts else None)
        if provider == "codex":
            opts = await asyncio.to_thread(_codex_model_options, {}) or fallback
            return opts, opts[0].id if opts else None
        if provider in {"cursor", "antigravity"}:
            catalog = await asyncio.wait_for(model_catalog_for(provider), timeout=1.5)
            opts = catalog.options or fallback
            return opts, getattr(catalog, "default_model", None) or (opts[0].id if opts else None)
    except Exception:
        # Catalog outages must not make persisted preferences inaccessible.
        pass
    return fallback, default_fallback


async def _provider_catalog() -> list[dict[str, object]]:
    from ..services.agent_stream.providers.spec import ReasoningEffortKind, get_spec

    quotas = await read_cached_quota_map()
    catalogs = await asyncio.gather(*(_catalog_model_options(p) for p in _CATALOG_PROVIDERS))
    providers: list[dict[str, object]] = []
    for provider, (options, default_model) in zip(_CATALOG_PROVIDERS, catalogs):
        spec = get_spec(AgentType(provider))
        supports_effort = spec.reasoning_effort in {
            ReasoningEffortKind.ENV_KEY,
            ReasoningEffortKind.MODEL_VARIANTS,
            ReasoningEffortKind.MODEL_ID_SUFFIX,
        }
        effort_options = (
            sorted(REASONING_EFFORTS)
            if spec.reasoning_effort == ReasoningEffortKind.ENV_KEY
            else (
                sorted(
                    {
                        effort.id
                        for option in options
                        for effort in option.supported_reasoning_efforts
                    }
                )
                if supports_effort
                else []
            )
        )
        quota = quotas.get("codex" if provider == "traex" else provider)
        quota_summary = (
            quota.model_dump(
                mode="json", include={"state", "available", "stale", "enforcing", "limits"}
            )
            if quota is not None
            else {
                "state": "unknown",
                "available": False,
                "stale": False,
                "enforcing": None,
                "limits": [],
            }
        )
        # The quota reader reports normalized percentages rather than raw units.
        # Expose these as used/remaining too, without inventing missing readings.
        for limit in quota_summary["limits"]:
            limit["used"] = limit.get("used_percent")
            limit["remaining"] = limit.get("remaining_percent")
        providers.append(
            {
                "provider": provider,
                "label": provider.capitalize(),
                "default_model": default_model,
                "models": [option.id for option in options],
                "model_options": [option.model_dump(mode="json") for option in options],
                "supports_effort": supports_effort,
                "effort_mode": spec.reasoning_effort.value,
                "effort_options": effort_options,
                "model_env_key": spec.model_env_key,
                "effort_env_key": spec.effort_env_keys[0] if spec.effort_env_keys else None,
                "quota_state": quota_summary["state"],
                "quota_summary": quota_summary,
            }
        )
    return providers


async def _cross_review_payload(settings: CrossReviewSettings) -> dict[str, object]:
    return {"settings": settings, "providers": await _provider_catalog()}


@router.get("/api/models/catalog")
async def get_model_catalog(
    current_user: User = Depends(get_current_user),
) -> dict[str, object]:
    settings = await asyncio.to_thread(read_cross_review_settings)
    return {
        "providers": await _provider_catalog(),
        "quota_reserve_percent": settings.quota_reserve_percent,
    }


@router.get("/api/subagents/settings")
@router.get("/api/goals/cross-review-settings")
async def get_cross_review_settings(
    current_user: User = Depends(get_current_user),
) -> dict[str, object]:
    return await _cross_review_payload(await asyncio.to_thread(read_cross_review_settings))


@router.put("/api/subagents/settings")
@router.put("/api/goals/cross-review-settings")
async def put_cross_review_settings(
    settings: CrossReviewSettings, current_user: User = Depends(get_current_user)
) -> dict[str, object]:
    await asyncio.to_thread(write_cross_review_settings, settings)
    return await _cross_review_payload(settings)


@router.patch("/api/subagents/settings")
@router.patch("/api/goals/cross-review-settings")
async def patch_cross_review_settings_endpoint(
    patch: CrossReviewSettingsPatch, current_user: User = Depends(get_current_user)
) -> dict[str, object]:
    updated = await asyncio.to_thread(patch_cross_review_settings, patch)
    return await _cross_review_payload(updated)


async def _dispatch_goal_turn(goal: GoalRun, prompt: str) -> str:
    """Send one Hub-managed Goal turn through the direct Chat transport."""
    from .agent_stream import (
        AgentStreamSendRequest,
        _get_tab_tailer_manager,
        _send_to_native,
        _terminal_tab_session_or_404,
    )

    turn_id = goal.pending_step_id
    if not turn_id:
        raise RuntimeError("Goal dispatch is missing its durable step id")
    session = _terminal_tab_session_or_404(goal.tab_id)
    # A steered turn shows the user's message and may replace whatever Chat
    # turn is still running; a plain continuation never interrupts anything.
    steered = goal.pending_input is not None
    if steered:
        visible_text = goal.pending_input
    elif goal.plan_first and goal.plan_pending:
        # The first ``plan_first`` turn plans only; label it as such rather
        # than as an ordinary continuation.
        visible_text = "Plan this Goal before starting"
    elif goal.strict_review and goal.strict_review_feedback:
        visible_text = f"Address strict cross-review round {goal.strict_review_rounds} findings"
    else:
        visible_text = "Continue active Goal"
    await _send_to_native(
        session,
        AgentStreamSendRequest(
            text=prompt,
            attachments=pending_goal_images(goal),
            client_turn_id=turn_id,
            delivery="steer" if steered else "normal",
        ),
        _get_tab_tailer_manager(),
        visible_text=visible_text,
        turn_metadata={"origin": "goal", "protocol": "goal-continuation-v1"},
    )
    return turn_id


async def validate_goal_images(tab_id: str, images: list[ChatImageAttachment]) -> None:
    """Reject invalid/unsupported images before changing or cancelling a Goal."""
    if not images:
        return
    from .agent_stream import (
        _capabilities_for,
        _decode_attachments,
        _get_tab_tailer_manager,
        _terminal_tab_session_or_404,
    )

    _decode_attachments(images)
    session = _terminal_tab_session_or_404(tab_id)
    capabilities = await _capabilities_for(session, _get_tab_tailer_manager())
    if not capabilities.supports_images:
        raise HTTPException(status_code=400, detail="This Chat does not support image attachments")


async def _cancel_goal_turn(goal: GoalRun) -> None:
    """Cancel only the Goal's current direct Chat turn."""
    from .agent_stream import (
        _get_tab_tailer_manager,
        _terminal_tab_session_or_404,
    )

    session = _terminal_tab_session_or_404(goal.tab_id)
    manager = _get_tab_tailer_manager()
    turn_id = goal.current_turn_id or goal.pending_step_id
    if turn_id is None:
        if await manager.turn_in_flight(session):
            raise RuntimeError("Goal turn identity is unknown; stop the current Chat turn first")
        return
    cancelled = await manager.cancel_turn(session, expected_turn_id=turn_id)
    if not cancelled and await manager.turn_in_flight(session):
        raise RuntimeError("a newer Chat turn is already in flight")


configure_goal_dispatch(
    _dispatch_goal_turn,
    cancel=_cancel_goal_turn,
    provider_resolver=resolve_goal_provider,
)


def _direct_chat_tab(tab_id: str) -> None:
    tab = ttyd_manager.get_tab(tab_id)
    if tab is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tab not found")
    if tab.session_kind != SessionKind.CHAT or tab.workspace_role is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Goals are available only for direct top-level native Chat tabs",
        )


async def _ensure_goal_ready(tab_id: str, *, check_busy: bool = True) -> None:
    from .agent_stream import _get_tab_tailer_manager, _terminal_tab_session_or_404

    session = _terminal_tab_session_or_404(tab_id)
    if session.chat_mode == ChatMode.PLAN:
        raise GoalPolicyError("Switch to Agent mode before starting or resuming a Goal")
    if check_busy and await _get_tab_tailer_manager().turn_in_flight(session):
        raise GoalPolicyError(
            "Wait for the current Chat turn to finish before starting or resuming a Goal"
        )


def _cancel_restart_for_mutation(goal: GoalRun, request_id: str) -> None:
    if request_id in goal.idempotency:
        return
    from ..services.restart_continuation import cancel_pending_continuation

    # Revoke before waiting for admission: provider preparation may be holding
    # that lock, but a new human control must still prevent its late submission.
    cancel_pending_continuation(goal.tab_id, None, goal_id=goal.id)


def _call(operation: Callable[..., GoalRun], *args: object) -> GoalRun:
    try:
        return operation(*args)
    except NativeGoalError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except (ValueError, GoalPolicyError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None


@router.post("/api/tabs/{tab_id}/goal", response_model=GoalRun, status_code=201)
async def create_goal(
    tab_id: str, body: GoalRunCreate, current_user: User = Depends(get_current_user)
) -> GoalRun:
    _direct_chat_tab(tab_id)
    async with get_goal_admission_lock(tab_id):
        manager = get_goal_manager()
        try:
            replay = manager.replay_create(tab_id, body)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
        if replay is not None:
            await _refresh_current(tab_id)
            replay = manager.get(replay.id)
            if replay.execution_owner == "provider_native":
                try:
                    return await manager.create_and_start(tab_id, body)
                except NativeGoalError as exc:
                    raise HTTPException(status_code=503, detail=str(exc)) from None
            return replay
        try:
            await _ensure_goal_ready(tab_id)
            await validate_goal_images(tab_id, body.attachments)
            with goal_image_input(tab_id, body.attachments):
                result = await manager.create_and_start(tab_id, body)
            if result.dispatch_state.value == "uncertain":
                raise HTTPException(status_code=503, detail=result.status_message)
            return result
        except NativeGoalError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        except (ValueError, GoalPolicyError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None


@router.get("/api/tabs/{tab_id}/goal/current", response_model=GoalRun | None)
async def current_goal(
    tab_id: str, current_user: User = Depends(get_current_user)
) -> GoalRun | None:
    _direct_chat_tab(tab_id)
    # A steer parks the Goal while cancelling/dispatching. Do not expose that
    # intermediate snapshot as a completed recovery to a lost-response client.
    async with get_goal_admission_lock(tab_id):
        return await _refresh_current(tab_id)


async def _refresh_current(tab_id: str) -> GoalRun | None:
    try:
        return await get_goal_manager().refresh_current(tab_id)
    except NativeGoalError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@router.get("/api/goals/{goal_id}", response_model=GoalRun)
async def get_goal(goal_id: str, current_user: User = Depends(get_current_user)) -> GoalRun:
    goal = _call(get_goal_manager().get, goal_id)
    _direct_chat_tab(goal.tab_id)
    async with get_goal_admission_lock(goal.tab_id):
        await _refresh_current(goal.tab_id)
        return _call(get_goal_manager().get, goal_id)


@router.patch("/api/goals/{goal_id}/objective", response_model=GoalRun)
async def update_goal_objective(
    goal_id: str,
    body: GoalObjectiveUpdate,
    current_user: User = Depends(get_current_user),
) -> GoalRun:
    try:
        manager = get_goal_manager()
        goal = manager.get(goal_id)
        _direct_chat_tab(goal.tab_id)
        async with get_goal_admission_lock(goal.tab_id):
            return await manager.update_objective(goal_id, body.client_request_id, body.objective)
    except NativeGoalError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except (ValueError, GoalPolicyError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.post("/api/goals/{goal_id}/pause", response_model=GoalRun)
async def pause_goal(
    goal_id: str,
    body: GoalMutationRequest,
    current_user: User = Depends(get_current_user),
) -> GoalRun:
    try:
        manager = get_goal_manager()
        goal = manager.get(goal_id)
        _cancel_restart_for_mutation(goal, body.client_request_id)
        async with get_goal_admission_lock(goal.tab_id):
            return await manager.pause(goal_id, body.client_request_id)
    except NativeGoalError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except (ValueError, GoalPolicyError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None


@router.post("/api/goals/{goal_id}/resume", response_model=GoalRun)
async def resume_goal(
    goal_id: str,
    body: GoalMutationRequest,
    current_user: User = Depends(get_current_user),
) -> GoalRun:
    try:
        manager = get_goal_manager()
        goal = manager.get(goal_id)
        _cancel_restart_for_mutation(goal, body.client_request_id)
        async with get_goal_admission_lock(goal.tab_id):
            goal = manager.get(goal_id)
            if body.client_request_id in goal.idempotency or (
                goal.status.value == "active" and not goal.resume_after_turn
            ):
                return await manager.resume(goal_id, body.client_request_id)
            await _ensure_goal_ready(goal.tab_id, check_busy=False)
            if goal.execution_owner == "provider_native":
                return await manager.resume(goal_id, body.client_request_id)
            if goal.dispatch_state.value != "idle":
                return await manager.resume(goal_id, body.client_request_id)
            from .agent_stream import (
                _get_tab_tailer_manager,
                _terminal_tab_session_or_404,
            )

            session = _terminal_tab_session_or_404(goal.tab_id)
            stream_manager = _get_tab_tailer_manager()
            if not await stream_manager.turn_in_flight(session):
                return await manager.resume(goal_id, body.client_request_id)
            # Even an already-deferred no-op must record the accepted request;
            # a later HTTP retry must not revoke a new restart generation.
            goal = await manager.resume(goal_id, body.client_request_id, after_current_turn=True)
            # The running turn may have ended before the deferral was stored.
            if not await stream_manager.turn_in_flight(session):
                goal = await manager.release_deferred_resume(goal_id)
            return goal
    except NativeGoalError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except (ValueError, GoalPolicyError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None


@router.post("/api/goals/{goal_id}/complete", response_model=GoalRun)
async def complete_goal(
    goal_id: str,
    body: GoalMutationRequest,
    current_user: User = Depends(get_current_user),
) -> GoalRun:
    try:
        manager = get_goal_manager()
        goal = manager.get(goal_id)
        _direct_chat_tab(goal.tab_id)
        _cancel_restart_for_mutation(goal, body.client_request_id)
        async with get_goal_admission_lock(goal.tab_id):
            return await manager.complete(goal_id, body.client_request_id)
    except NativeGoalError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except (ValueError, GoalPolicyError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None


@router.post("/api/goals/{goal_id}/clear", response_model=GoalRun)
async def clear_goal(
    goal_id: str,
    body: GoalMutationRequest,
    current_user: User = Depends(get_current_user),
) -> GoalRun:
    try:
        manager = get_goal_manager()
        goal = manager.get(goal_id)
        _cancel_restart_for_mutation(goal, body.client_request_id)
        async with get_goal_admission_lock(goal.tab_id):
            return await manager.clear(goal_id, body.client_request_id)
    except NativeGoalError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except (ValueError, GoalPolicyError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None


@router.patch("/api/goals/{goal_id}/budget", deprecated=True)
async def update_goal_budget(goal_id: str, current_user: User = Depends(get_current_user)) -> None:
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Goal budgets have been removed. Refresh Chat to use the simplified Goal controls.",
    )
