"""Tier-aware provider, model, effort, and fast resolution for Hub subagents."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Dict, Optional, Tuple

from ..models import AgentType, StreamModelOption
from ..models.subagent import SubagentCreate
from .agent_stream.providers.spec import all_specs

logger = logging.getLogger(__name__)


async def resolve_subagent_target_defaults(
    req: SubagentCreate,
    *,
    resolve_env: Callable[[Optional[str], Dict[str, str]], Dict[str, str]],
    error_cls: type[Exception],
) -> Tuple[AgentType, Optional[str], Optional[str], Dict[str, str]]:
    """Resolve ``(agent_type, model, effort, base_env)`` for ``SubagentService``."""
    from .cross_review_settings import read_subagent_settings
    from .cross_reviewer import (
        CrossReviewCandidate,
        _live_maso_candidates,
        discover_priority_maso,
        extract_resolved_fast,
        is_candidate_below_reserve,
        is_candidate_quota_exhausted,
        read_cached_quota_map,
        resolve_candidate_variant,
        resolve_priority_target,
    )
    from .env_preset_resolver import (
        PRIORITY_ENV_PRESET_KEY,
        EnvPresetNotFoundError,
        EnvPresetParseError,
        merge_priority_env,
        split_priority_env,
    )

    agent_type = req.agent_type
    tier = req.tier or "primary"
    if agent_type == AgentType.TERMINAL:
        raise error_cls(400, "agent_type must be a Chat provider, not terminal")
    try:
        env = resolve_env(req.env_preset, dict(req.env))
    except ValueError as exc:
        raise error_cls(400, str(exc)) from exc

    model = req.model.strip() if req.model else None
    effort = req.effort.strip().lower() if req.effort else None
    quota_map = await read_cached_quota_map()
    default_model: str | None = None
    default_effort: str | None = None
    if agent_type is None:
        target = await resolve_priority_target(
            tier,
            maso_env=env,
            quota_by_provider=quota_map,
            allowed_agent_types={
                AgentType.CLAUDE,
                AgentType.CODEX,
                AgentType.CURSOR,
                AgentType.MASO,
                AgentType.ANTIGRAVITY,
                AgentType.TRAEX,
            },
        )
        if target is None:
            raise error_cls(503, "No eligible subagent provider is available")
        agent_type, default_model, default_effort, target_env = target
        if req.env_preset:
            # An explicit request preset replaces the entry preset wholesale,
            # including credentials and endpoint keys, instead of mixing them.
            target_env, _ = split_priority_env(target_env, req.env_preset)
        spec = all_specs()[agent_type]
        model_keys = {spec.model_env_key, *spec.effort_env_keys}
        # A priority entry's env preset contributes the real model env (for
        # example a third-party Claude gateway model); keep those keys so the
        # recorded model and launch env match what the preset pins.
        preset_pinned = PRIORITY_ENV_PRESET_KEY in target_env
        env = {
            **{k: v for k, v in target_env.items() if preset_pinned or k not in model_keys},
            **env,
        }

    spec = all_specs()[agent_type]
    env_model = (env.get(spec.model_env_key) or "").strip() if spec.model_env_key else ""
    model = model or env_model or None
    effort = effort or next(
        (env[key].strip().lower() for key in spec.effort_env_keys if (env.get(key) or "").strip()),
        None,
    )
    catalog: list[StreamModelOption] = []
    discovered_default: str | None = None
    chosen: Any = None
    if req.agent_type is None:
        model = model or default_model
        effort = effort or default_effort
        if agent_type == AgentType.MASO and (not model or effort):
            base_url, catalog, discovered_default = await discover_priority_maso(env=env)
            if base_url:
                env.setdefault("MASO_BASE_URL", base_url)
            model = model or discovered_default
    else:
        settings = await asyncio.to_thread(read_subagent_settings)
        tier_preferences = (
            [*settings.lightweight_candidates, *settings.preferred_candidates]
            if tier == "lightweight"
            else list(settings.preferred_candidates)
        )
        matching = [
            pref
            for pref in tier_preferences
            if pref.provider == agent_type.value and (model is None or pref.model in {None, model})
        ]
        needs_maso_discovery = agent_type == AgentType.MASO and (
            not model
            or bool(effort)
            or any(pref.model is None or bool(pref.effort) for pref in matching)
        )
        base_url = None
        if needs_maso_discovery:
            base_url, catalog, discovered_default = await discover_priority_maso(env=env)
            if base_url:
                env.setdefault("MASO_BASE_URL", base_url)

        def _pref_candidate(pref: Any) -> CrossReviewCandidate:
            pref_model = pref.model or (
                discovered_default if agent_type == AgentType.MASO else None
            )
            preset = (getattr(pref, "env_preset", None) or "").strip() or None
            pref_env = env
            if preset and not req.env_preset:
                try:
                    pref_env = {**merge_priority_env(preset), **env}
                except (EnvPresetNotFoundError, EnvPresetParseError):
                    # A deleted preset must not break the whole settings list.
                    pref_env = env
                    preset = None
            cand = CrossReviewCandidate(
                pref.provider,
                pref_model,
                pref.effort,
                pref_env,
                env_preset=(req.env_preset or preset),
            )
            if agent_type == AgentType.MASO and pref.effort and catalog:
                resolved_pref = resolve_candidate_variant(cand, catalog)
                if resolved_pref is not None:
                    return resolved_pref
            return cand

        matching.sort(
            key=lambda pref: is_candidate_below_reserve(
                _pref_candidate(pref),
                quota_map,
                settings.quota_reserve_percent,
            )
        )
        chosen = next(
            (
                pref
                for pref in matching
                if not is_candidate_quota_exhausted(
                    _pref_candidate(pref),
                    quota_map,
                )
            ),
            matching[0] if matching else None,
        )
        if chosen:
            model = model or chosen.model
            effort = effort or chosen.effort
            preset = (getattr(chosen, "env_preset", None) or "").strip() or None
            if preset and not req.env_preset:
                try:
                    preset_env = merge_priority_env(preset)
                except (EnvPresetNotFoundError, EnvPresetParseError) as exc:
                    # Explicit provider requests must stay usable even when a
                    # saved global preset was deleted; fall back to provider env.
                    logger.warning(
                        "subagent: ignoring unavailable env preset %s for %s: %s",
                        preset,
                        chosen.provider,
                        exc,
                    )
                    preset_env = {}
                # An explicit request env/model still wins over the stored preset.
                env = {**preset_env, **env}
                model_key = spec.model_env_key
                preset_model = (env.get(model_key) or "").strip() if model_key else ""
                model = model or preset_model or None
        if agent_type == AgentType.MASO and not model:
            if tier == "lightweight" and base_url and catalog:
                lw_pool = [
                    c
                    for c in _live_maso_candidates(catalog, base_url, lightweight=True)
                    if not is_candidate_quota_exhausted(c, quota_map)
                ]
                if lw_pool:
                    lw_pool.sort(
                        key=lambda c: is_candidate_below_reserve(
                            c, quota_map, settings.quota_reserve_percent
                        )
                    )
                    model = lw_pool[0].model
            model = model or discovered_default

    fast = req.fast
    if fast is None:
        if req.agent_type is not None and chosen is not None:
            fast = True if getattr(chosen, "fast", False) else None
        elif req.agent_type is None and extract_resolved_fast(agent_type, model, env):
            fast = True
    effective_preset = (req.env_preset or env.get(PRIORITY_ENV_PRESET_KEY) or "").strip() or None
    candidate = CrossReviewCandidate(
        agent_type.value, model, effort, env, env_preset=effective_preset
    )
    if agent_type in {AgentType.MASO, AgentType.CURSOR} and (
        effort or (fast and agent_type == AgentType.CURSOR)
    ):
        if agent_type == AgentType.CURSOR:
            from .agent_stream.native import available_models_for

            catalog = await available_models_for("cursor")
        if effort:
            resolved = resolve_candidate_variant(candidate, catalog)
            if resolved is None:
                raise error_cls(400, "The selected model does not advertise that reasoning effort")
            model, effort = resolved.model, resolved.effort
            candidate = resolved
        if fast and agent_type == AgentType.CURSOR and model:
            from .cross_reviewer import resolve_cursor_fast_model

            model = resolve_cursor_fast_model(model, catalog)
            candidate = CrossReviewCandidate(
                agent_type.value, model, effort, env, env_preset=effective_preset
            )
    from .agent_stream.providers.model_options import apply_provider_fast_env

    apply_provider_fast_env(agent_type, env, model=model, fast=fast)
    if is_candidate_quota_exhausted(candidate, quota_map):
        raise error_cls(503, "The requested subagent provider/model is quota-exhausted")
    return agent_type, model, effort, env


async def purge_subagents_by_name_prefix(
    service: Any, prefix: str = "Patrol triage: "
) -> list[str]:
    """Remove legacy subagent records (and their owned tabs) matching ``prefix``."""
    import logging

    logger = logging.getLogger(__name__)
    if not prefix:
        return []
    if not service._started and not service._subagents:
        await asyncio.to_thread(service._load)
    matched = [
        record for record in list(service._subagents.values()) if record.name.startswith(prefix)
    ]
    purged_ids: list[str] = []
    retained_ids: set[str] = set()
    for record in matched:
        await service._cancel_running(record)
        tab_retired = True
        if record.tab_id:
            tab = service.runtime.get_tab(record.tab_id)
            if tab is not None and tab.subagent_id == record.id:
                tab_retired = False
                if service.runtime.delete_tab is not None:
                    try:
                        tab_retired = bool(await service.runtime.delete_tab(record.tab_id))
                    except Exception:
                        logger.exception("Failed to delete subagent tab %s", record.tab_id)
                else:
                    tab_retired = await service._archive_tab(record.tab_id)
                if not tab_retired and service.runtime.get_tab(record.tab_id) is None:
                    tab_retired = True
        if not tab_retired:
            retained_ids.add(record.id)
            continue
        service._subagents.pop(record.id, None)
        purged_ids.append(record.id)
    for tab in list(service.runtime.list_tabs()):
        if (
            tab.subagent_id
            and tab.name.startswith(prefix)
            and not tab.workspace_id
            and tab.subagent_id not in retained_ids
            and tab.subagent_id not in service._subagents
        ):
            if service.runtime.delete_tab is not None:
                try:
                    await service.runtime.delete_tab(tab.id)
                    continue
                except Exception:
                    logger.exception("Failed to delete orphan subagent tab %s", tab.id)
            await service._archive_tab(tab.id)
    if purged_ids:
        try:
            await service._save()
        except Exception:
            logger.exception("Failed to persist subagent state after purging %s*", prefix)
    return purged_ids


def resolve_subagent_workspace_attribution(parent: Any, cwd: str) -> Optional[Tuple[str, str]]:
    """Production ResolveWorkspace: parent workspace first, cwd lookup fallback."""
    from ..models import ExecutionTarget
    from .workspace_identity import (
        InvalidLocalAgentCwdError,
        validate_local_agent_cwd_for_workspace,
    )
    from .workspace_manager import workspace_manager

    if parent is not None and parent.workspace_id:
        workspace = workspace_manager.get_workspace(parent.workspace_id)
        if workspace is not None:
            if workspace.target == ExecutionTarget.REMOTE:
                return workspace.id, workspace.name
            try:
                validate_local_agent_cwd_for_workspace(
                    workspace.path,
                    cwd,
                    member_paths=tuple(getattr(workspace, "member_paths", ()) or ()),
                )
            except InvalidLocalAgentCwdError:
                pass
            else:
                return workspace.id, workspace.name
    workspace = workspace_manager.find_workspace_for_local_path(cwd)
    return (workspace.id, workspace.name) if workspace is not None else None


def build_default_subagent_runtime(
    *,
    runtime_cls: Any,
    interaction_error_cls: type[Exception],
    resolve_workspace: Any,
    is_tab_busy: Any,
    notify_parent_tab: Any,
) -> Any:
    """Construct the default production SubagentRuntime."""
    from . import ttyd_manager
    from .env_preset_resolver import merge_env_with_preset

    async def run_turn(
        tab_id: str,
        text: str,
        turn_id: str,
        visible_text: str,
        timeout_seconds: float,
        *,
        deadline_controller: Any = None,
    ) -> str:
        from ..api.agent_stream import (
            ExternalInteractionRequired,
            dispatch_tab_chat_and_wait,
        )

        try:
            return await dispatch_tab_chat_and_wait(
                tab_id,
                text,
                turn_id,
                visible_text=visible_text,
                timeout_seconds=timeout_seconds,
                prefer_final_text=True,
                deadline_controller=deadline_controller,
            )
        except ExternalInteractionRequired as exc:
            raise interaction_error_cls(str(exc)) from exc

    async def collect_salvage(record: Any, turn: Any, stream_turn_ids: "tuple[str, ...]") -> Any:
        from ..api import agent_stream
        from .subagent_salvage import collect_salvage as read_salvage

        store = None
        session = (
            agent_stream._terminal_tab_stream_session(record.tab_id) if record.tab_id else None
        )
        manager = agent_stream._tab_tailer_manager
        if session is not None and manager is not None:
            store = manager.get_store(session.workspace_id, session.id)
        return await read_salvage(
            store=store,
            turn_ids=list(stream_turn_ids),
            cwd=record.cwd,
        )

    def list_tabs() -> Any:
        return [process.to_schema() for process in list(ttyd_manager.processes.values())]

    async def nudge_tab(tab_id: str, message: str, turn_id: str) -> bool:
        from ..api import agent_stream

        session = agent_stream._terminal_tab_stream_session(tab_id)
        manager = agent_stream._tab_tailer_manager
        if session is None or manager is None:
            return False
        return bool(await manager.nudge_active_turn(session, message, turn_id))

    def reset_efficiency(tab_id: str) -> None:
        from ..api import agent_stream

        manager = agent_stream._tab_tailer_manager
        if manager is None:
            return
        tailer = manager.get_tailer(f"terminal-tab-{tab_id}")
        transport = getattr(tailer, "native_transport", None) if tailer is not None else None
        reset_fn = getattr(transport, "mark_efficiency_resumed", None)
        if callable(reset_fn):
            reset_fn()

    async def enqueue_parent_advisory(tab_id: str, **kwargs: Any) -> str:
        from ..api.routes.agent_stream import messages as chat_messages

        receipt = await chat_messages.enqueue_subagent_advisory(tab_id, **kwargs)
        return receipt.message_id

    async def retire_parent_advisory(tab_id: str, **kwargs: Any) -> int:
        from ..api.routes.agent_stream import messages as chat_messages

        return await chat_messages.retire_subagent_advisory(tab_id, **kwargs)

    return runtime_cls(
        create_tab=ttyd_manager.create_tab,
        run_turn=run_turn,
        archive_tab=ttyd_manager.archive_tab,
        get_tab=ttyd_manager.get_tab,
        list_tabs=list_tabs,
        resolve_env=lambda preset, env: merge_env_with_preset(preset=preset, explicit_env=env),
        resolve_workspace=resolve_workspace,
        detach_tab=ttyd_manager.detach_subagent_tab,
        delete_tab=ttyd_manager.delete_tab,
        is_tab_busy=is_tab_busy,
        notify_parent_tab=notify_parent_tab,
        collect_salvage=collect_salvage,
        nudge_tab=nudge_tab,
        reset_efficiency=reset_efficiency,
        enqueue_parent_advisory=enqueue_parent_advisory,
        retire_parent_advisory=retire_parent_advisory,
    )
