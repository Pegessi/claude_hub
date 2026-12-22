"""Authenticated lifecycle API for direct Chat Goals."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException, status

from ..auth.dependencies import get_current_user
from ..models import (
    AgentType,
    ChatMode,
    GoalMutationRequest,
    GoalRun,
    GoalRunCreate,
    ProviderQuota,
    SessionKind,
    StreamModelOption,
    User,
)
from ..models.chat_image import ChatImageAttachment
from ..models.goal_run import GoalObjectiveUpdate, SubagentModelPreference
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
from ..services.provider_quota import snapshot_cached_provider_quota
from ..services.ttyd_manager import ttyd_manager
from .routes.goal_provider import resolve_goal_provider

logger = logging.getLogger(__name__)

router = APIRouter(tags=["goals"])


_CATALOG_PROVIDERS = ("maso", "codex", "claude", "cursor", "traex", "antigravity")
_MASO_CATALOG_POSITIVE_TTL_S = 60.0
_MASO_CATALOG_NEGATIVE_TTL_S = 15.0
_LIVE_CATALOG_WAIT_SECONDS = 1.5
_DEFAULT_READ_CACHED_QUOTA_MAP = read_cached_quota_map


@dataclass
class _MasoCatalogCacheEntry:
    options: list[StreamModelOption]
    default_model: str | None
    expires_at: float
    is_fallback: bool = False


_maso_catalog_cache: _MasoCatalogCacheEntry | None = None
_catalog_refresh_tasks: dict[str, asyncio.Task[tuple[list[StreamModelOption], str | None]]] = {}
_live_cli_fallback_cache: dict[str, tuple[list[StreamModelOption], str | None]] = {}
_live_quota_fallback_cache: dict[str, ProviderQuota] | None = None
_catalog_cache_test_scope: str | None = None


def _probes_enabled() -> bool:
    return not (
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS") != "1"
    )


def reset_provider_catalog_cache() -> None:
    """Clear process-local catalog cache state and cancel any detached refresh tasks."""
    global _maso_catalog_cache, _live_quota_fallback_cache
    _maso_catalog_cache = None
    _live_cli_fallback_cache.clear()
    _live_quota_fallback_cache = None
    tasks = list(_catalog_refresh_tasks.values())
    _catalog_refresh_tasks.clear()
    for task in tasks:
        if not task.done():
            task.cancel()


def _sync_test_cache_scope() -> None:
    """Keep cached catalog entries isolated per pytest test without affecting production."""
    global _catalog_cache_test_scope
    current_test = os.environ.get("PYTEST_CURRENT_TEST")
    if current_test != _catalog_cache_test_scope:
        reset_provider_catalog_cache()
        _catalog_cache_test_scope = current_test


def _static_fallback_options(provider: str) -> tuple[list[StreamModelOption], str | None]:
    from ..services.agent_stream import native

    fallback = list(native._static_options(provider))
    if provider == "cursor":
        fallback = list(native._group_cursor_model_options(fallback))
    default_fallback = fallback[0].id if fallback else None
    return fallback, default_fallback


def _consume_catalog_task_exception(
    task: asyncio.Task[tuple[list[StreamModelOption], str | None]],
) -> None:
    if not task.cancelled():
        task.exception()


def _ensure_maso_catalog_refresh_task() -> (
    asyncio.Task[tuple[list[StreamModelOption], str | None]] | None
):
    existing = _catalog_refresh_tasks.get("maso")
    if existing is not None and not existing.done():
        return existing
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return None

    async def _run() -> tuple[list[StreamModelOption], str | None]:
        global _maso_catalog_cache
        fallback, default_fallback = _static_fallback_options("maso")
        try:
            _, options, default_model = await discover_maso_service({})
            resolved_opts = list(options) if options else fallback
            resolved_default = default_model or (
                resolved_opts[0].id if resolved_opts else default_fallback
            )
            _maso_catalog_cache = _MasoCatalogCacheEntry(
                options=resolved_opts,
                default_model=resolved_default,
                expires_at=time.monotonic() + _MASO_CATALOG_POSITIVE_TTL_S,
                is_fallback=not options,
            )
            return resolved_opts, resolved_default
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Background MASO model catalog refresh failed", exc_info=True)
            if _maso_catalog_cache is not None and not _maso_catalog_cache.is_fallback:
                _maso_catalog_cache = _MasoCatalogCacheEntry(
                    options=_maso_catalog_cache.options,
                    default_model=_maso_catalog_cache.default_model,
                    expires_at=time.monotonic() + _MASO_CATALOG_NEGATIVE_TTL_S,
                    is_fallback=False,
                )
                return _maso_catalog_cache.options, _maso_catalog_cache.default_model
            _maso_catalog_cache = _MasoCatalogCacheEntry(
                options=fallback,
                default_model=default_fallback,
                expires_at=time.monotonic() + _MASO_CATALOG_NEGATIVE_TTL_S,
                is_fallback=True,
            )
            return fallback, default_fallback
        finally:
            if _catalog_refresh_tasks.get("maso") is task:
                _catalog_refresh_tasks.pop("maso", None)

    task = asyncio.create_task(_run())
    task.add_done_callback(_consume_catalog_task_exception)
    _catalog_refresh_tasks["maso"] = task
    return task


def _is_default_native_model_catalog(native_mod: object) -> bool:
    fn = getattr(native_mod, "model_catalog_for", None)
    return (
        getattr(fn, "__module__", None) == getattr(native_mod, "__name__", None)
        and getattr(fn, "__qualname__", None) == "model_catalog_for"
    )


def _ensure_cli_catalog_refresh_task(
    provider: str,
) -> asyncio.Task[tuple[list[StreamModelOption], str | None]] | None:
    existing = _catalog_refresh_tasks.get(provider)
    if existing is not None and not existing.done():
        return existing
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return None

    async def _run() -> tuple[list[StreamModelOption], str | None]:
        from ..config import settings
        from ..services.agent_stream import native

        fallback, default_fallback = _static_fallback_options(provider)
        try:
            probe_timeout = (
                settings.cursor_models_probe_timeout_seconds
                if provider == "cursor"
                else min(settings.antigravity_models_probe_timeout_seconds, 5.0)
            )
            catalog = await asyncio.wait_for(
                native.model_catalog_for(provider), timeout=probe_timeout
            )
            opts = list(catalog.options) if catalog.options else fallback
            resolved_default = getattr(catalog, "default_model", None) or (
                opts[0].id if opts else default_fallback
            )
            if catalog.options and (
                not _is_default_native_model_catalog(native) or provider not in native._models_cache
            ):
                _live_cli_fallback_cache[provider] = (opts, resolved_default)
            return opts, resolved_default
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Background %s model catalog refresh failed", provider, exc_info=True)
            return fallback, default_fallback
        finally:
            if _catalog_refresh_tasks.get(provider) is task:
                _catalog_refresh_tasks.pop(provider, None)

    task = asyncio.create_task(_run())
    task.add_done_callback(_consume_catalog_task_exception)
    _catalog_refresh_tasks[provider] = task
    return task


def schedule_provider_catalog_prewarm() -> None:
    """Kick off non-blocking background probes so catalog and quota caches are warm."""
    if not _probes_enabled():
        return
    from ..services.agent_stream import native

    _ensure_maso_catalog_refresh_task()
    for provider in ("cursor", "antigravity"):
        native.schedule_model_catalog_refresh(provider)
    snapshot_cached_provider_quota(trigger_refresh=True)


async def cancel_provider_catalog_tasks() -> None:
    """Cancel and drain any detached catalog refresh tasks during backend shutdown."""
    from ..services.agent_stream import native

    tasks = list(_catalog_refresh_tasks.values())
    _catalog_refresh_tasks.clear()
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await native.cancel_model_catalog_refresh_tasks()
    # Quota readings keep a one-shot warm-up timer chain and detached probes;
    # both must end with the process that owns them. A probe holds a CLI
    # subprocess, so its cancellation has to be awaited rather than requested.
    from ..services.provider_quota_cache import cancel_pending_refreshes

    quota_tasks = cancel_pending_refreshes()
    if quota_tasks:
        await asyncio.gather(*quota_tasks, return_exceptions=True)


def _catalog_model_options_cached(provider: str) -> tuple[list[StreamModelOption], str | None]:
    """Read provider models strictly from memory/local cache without blocking on live probes."""
    from ..services.agent_stream import native

    fallback, default_fallback = _static_fallback_options(provider)
    if not _probes_enabled():
        return fallback, default_fallback
    now = time.monotonic()
    if provider == "maso":
        entry = _maso_catalog_cache
        if entry is not None:
            if entry.expires_at <= now:
                _ensure_maso_catalog_refresh_task()
            return entry.options, entry.default_model
        _ensure_maso_catalog_refresh_task()
        return fallback, default_fallback
    if provider == "codex":
        try:
            opts = native._codex_model_options({}) or fallback
            return list(opts), opts[0].id if opts else default_fallback
        except Exception:
            return fallback, default_fallback
    if provider in {"cursor", "antigravity"}:
        if provider in _live_cli_fallback_cache:
            return _live_cli_fallback_cache[provider]
        if not _is_default_native_model_catalog(native):
            _ensure_cli_catalog_refresh_task(provider)
            return fallback, default_fallback
        catalog = native.cached_model_catalog_for(provider, trigger_refresh=True)
        opts = list(catalog.options) if catalog.options else fallback
        return opts, getattr(catalog, "default_model", None) or (
            opts[0].id if opts else default_fallback
        )
    return fallback, default_fallback


async def _catalog_model_options_live(provider: str) -> tuple[list[StreamModelOption], str | None]:
    """Resolve provider models for ``/api/models/catalog`` without killing slow CLI probes."""
    from ..services.agent_stream import native

    fallback, default_fallback = _static_fallback_options(provider)
    if not _probes_enabled():
        return fallback, default_fallback
    now = time.monotonic()
    try:
        if provider == "maso":
            entry = _maso_catalog_cache
            if entry is not None and entry.expires_at > now:
                return entry.options, entry.default_model
            task = _ensure_maso_catalog_refresh_task()
            if task is not None:
                try:
                    return await asyncio.wait_for(
                        asyncio.shield(task), timeout=_LIVE_CATALOG_WAIT_SECONDS
                    )
                except TimeoutError:
                    if entry is not None:
                        return entry.options, entry.default_model
                    return fallback, default_fallback
            return fallback, default_fallback
        if provider == "codex":
            opts = await asyncio.to_thread(native._codex_model_options, {}) or fallback
            return list(opts), opts[0].id if opts else default_fallback
        if provider in {"cursor", "antigravity"}:
            model_entry = (
                native._models_cache.get(provider)
                if _is_default_native_model_catalog(native)
                else None
            )
            if model_entry is not None and model_entry.expires_at > now:
                catalog = native.cached_model_catalog_for(provider, trigger_refresh=True)
                opts = list(catalog.options) if catalog.options else fallback
                return opts, getattr(catalog, "default_model", None) or (
                    opts[0].id if opts else default_fallback
                )
            task = _ensure_cli_catalog_refresh_task(provider)
            if task is not None:
                try:
                    return await asyncio.wait_for(
                        asyncio.shield(task), timeout=_LIVE_CATALOG_WAIT_SECONDS
                    )
                except TimeoutError:
                    if model_entry is not None:
                        return list(model_entry.options), (
                            model_entry.options[0].id if model_entry.options else default_fallback
                        )
                    return fallback, default_fallback
            return fallback, default_fallback
    except Exception:
        # Catalog outages must not make persisted preferences inaccessible.
        pass
    return fallback, default_fallback


_catalog_model_options = _catalog_model_options_live
_DEFAULT_CATALOG_MODEL_OPTIONS = _catalog_model_options_live


async def _provider_catalog(*, wait_for_probes: bool = False) -> list[dict[str, object]]:
    global _live_quota_fallback_cache
    from ..services.agent_stream.providers.spec import ReasoningEffortKind, get_spec

    _sync_test_cache_scope()
    quotas: dict[str, ProviderQuota]
    if _catalog_model_options is not _DEFAULT_CATALOG_MODEL_OPTIONS:
        quotas_result, catalogs = await asyncio.gather(
            read_cached_quota_map(),
            asyncio.gather(*(_catalog_model_options(p) for p in _CATALOG_PROVIDERS)),
        )
        quotas = dict(quotas_result)
    elif not _probes_enabled():
        quotas = {}
        catalogs = [_static_fallback_options(p) for p in _CATALOG_PROVIDERS]
    elif wait_for_probes:
        quotas_result, catalogs = await asyncio.gather(
            read_cached_quota_map(),
            asyncio.gather(*(_catalog_model_options_live(p) for p in _CATALOG_PROVIDERS)),
        )
        quotas = dict(quotas_result)
        _live_quota_fallback_cache = quotas
    else:
        if read_cached_quota_map is not _DEFAULT_READ_CACHED_QUOTA_MAP:
            quotas = dict(_live_quota_fallback_cache) if _live_quota_fallback_cache else {}
        else:
            quotas = snapshot_cached_provider_quota(trigger_refresh=True)
            if not quotas and _live_quota_fallback_cache:
                quotas = dict(_live_quota_fallback_cache)
        catalogs = [_catalog_model_options_cached(p) for p in _CATALOG_PROVIDERS]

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
        if quota is not None and quota.credit_balance is not None:
            quota_summary["credit_balance"] = quota.credit_balance
        if quota is not None and quota.plan is not None:
            quota_summary["plan"] = quota.plan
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
                "supports_fast": any(option.supports_fast for option in options)
                or spec.fast_env_key is not None,
                "model_env_key": spec.model_env_key,
                "effort_env_key": spec.effort_env_keys[0] if spec.effort_env_keys else None,
                "fast_env_key": spec.fast_env_key,
                "quota_state": quota_summary["state"],
                "quota_summary": quota_summary,
            }
        )
    return providers


async def _cross_review_payload(settings: CrossReviewSettings) -> dict[str, object]:
    return {"settings": settings, "providers": await _provider_catalog(wait_for_probes=False)}


@router.get("/api/models/catalog")
async def get_model_catalog(
    current_user: User = Depends(get_current_user),
) -> dict[str, object]:
    settings = await asyncio.to_thread(read_cross_review_settings)
    return {
        "providers": await _provider_catalog(wait_for_probes=True),
        "quota_reserve_percent": settings.quota_reserve_percent,
    }


@router.get("/api/subagents/settings")
@router.get("/api/goals/cross-review-settings")
async def get_cross_review_settings(
    current_user: User = Depends(get_current_user),
) -> dict[str, object]:
    return await _cross_review_payload(await asyncio.to_thread(read_cross_review_settings))


def _validate_priority_env_presets(
    *groups: list[SubagentModelPreference] | None,
) -> None:
    """Reject saving an entry that references an unknown or unparsable env preset."""
    from ..services.env_preset_resolver import (
        EnvPresetNotFoundError,
        EnvPresetParseError,
        resolve_env_preset,
    )

    presets = {
        preset
        for group in groups
        for pref in group or ()
        if (preset := (getattr(pref, "env_preset", None) or "").strip())
    }
    for preset in sorted(presets):
        try:
            resolve_env_preset(preset)
        except EnvPresetNotFoundError:
            raise HTTPException(status_code=400, detail=f"Unknown env preset: {preset}") from None
        except EnvPresetParseError as exc:
            raise HTTPException(
                status_code=400, detail=f"Invalid env preset {preset}: {exc}"
            ) from None


@router.put("/api/subagents/settings")
@router.put("/api/goals/cross-review-settings")
async def put_cross_review_settings(
    settings: CrossReviewSettings, current_user: User = Depends(get_current_user)
) -> dict[str, object]:
    _validate_priority_env_presets(settings.preferred_candidates, settings.lightweight_candidates)
    await asyncio.to_thread(write_cross_review_settings, settings)
    return await _cross_review_payload(settings)


@router.patch("/api/subagents/settings")
@router.patch("/api/goals/cross-review-settings")
async def patch_cross_review_settings_endpoint(
    patch: CrossReviewSettingsPatch, current_user: User = Depends(get_current_user)
) -> dict[str, object]:
    _validate_priority_env_presets(patch.preferred_candidates, patch.lightweight_candidates)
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
        from ..services.subagent_parent_notify import current_subagent_goal_handoff

        handoff = current_subagent_goal_handoff()
        if handoff is not None and handoff.label:
            visible_text = f"Continue active Goal ({handoff.label})"
        elif handoff is not None:
            visible_text = "Continue active Goal with sub-agent result"
        else:
            visible_text = "Continue active Goal"
    manager = _get_tab_tailer_manager()
    active_turn_fn = getattr(manager, "active_turn_id", None)
    active_before = await active_turn_fn(session) if callable(active_turn_fn) else None
    turn_metadata: dict[str, object] = {
        "origin": "goal",
        "protocol": "goal-continuation-v1",
    }
    if goal.signal_recovery_text is not None or goal.signal_recovery_attempts > 0:
        turn_metadata["goal_turn_kind"] = "signal_recovery"
        if not steered:
            turn_metadata["skip_subagent_results"] = True
    elif goal.plan_first and (
        goal.plan_pending or (goal.plan is not None and not goal.plan_answered)
    ):
        turn_metadata["goal_turn_kind"] = "plan_only"
        if not steered:
            turn_metadata["skip_subagent_results"] = True
    try:
        await _send_to_native(
            session,
            AgentStreamSendRequest(
                text=prompt,
                attachments=pending_goal_images(goal),
                client_turn_id=turn_id,
                delivery="steer" if steered else "normal",
            ),
            manager,
            visible_text=visible_text,
            turn_metadata=turn_metadata,
        )
    except BaseException as exc:
        active_after = await active_turn_fn(session) if callable(active_turn_fn) else None
        if active_before and active_after == active_before and active_after != turn_id:
            setattr(exc, "_preserved_goal_turn_id", active_after)
        raise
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


async def _can_steer_goal_turn_in_place(
    manager: object,
    session: object,
    expected_turn_id: str,
) -> bool:
    """Return True when the active Goal turn can be steered in-place by ``_dispatch_goal_turn``."""
    from ..services.agent_stream.interrupted_turn import is_background_turn_metadata

    active_turn_fn = getattr(manager, "active_turn_id", None)
    if callable(active_turn_fn):
        active_id = await active_turn_fn(session)
        if active_id != expected_turn_id:
            return False
    manager_probe = getattr(manager, "can_steer_active_turn_in_place", None)
    if callable(manager_probe):
        return bool(manager_probe(session, expected_turn_id))
    get_tailer = getattr(manager, "get_tailer", None)
    session_id = getattr(session, "id", None)
    tailer = (
        get_tailer(session_id) if callable(get_tailer) and isinstance(session_id, str) else None
    )
    if tailer is None or getattr(tailer, "_active_turn_id", None) != expected_turn_id:
        return False
    tailer_probe = getattr(tailer, "can_steer_active_turn_in_place", None)
    if callable(tailer_probe):
        return bool(tailer_probe(expected_turn_id))
    if is_background_turn_metadata(
        expected_turn_id, getattr(tailer, "_active_turn_metadata", None)
    ):
        return False
    transport = getattr(tailer, "native_transport", None)
    if transport is None or not getattr(transport, "turn_in_flight", False):
        return False
    probe = getattr(transport, "can_steer_in_place", None)
    if callable(probe):
        return bool(probe())
    return bool(
        getattr(transport, "supports_active_steering", False)
        and callable(getattr(transport, "steer_active_turn", None))
    )


async def _cancel_goal_turn(goal: GoalRun, *, for_steer: bool = False) -> None:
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
    if for_steer and await _can_steer_goal_turn_in_place(manager, session, turn_id):
        return
    cancelled = await manager.cancel_turn(session, expected_turn_id=turn_id)
    if not cancelled and await manager.turn_in_flight(session):
        raise RuntimeError("a newer Chat turn is already in flight")


def _notify_inbox_tab_ready(tab_id: str) -> None:
    from .routes.agent_stream import messages

    inbox = getattr(messages, "_inbox", None)
    if inbox is not None:
        inbox.note_runtime_ready(tab_id)


configure_goal_dispatch(
    _dispatch_goal_turn,
    cancel=_cancel_goal_turn,
    provider_resolver=resolve_goal_provider,
    on_tab_ready=_notify_inbox_tab_ready,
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
