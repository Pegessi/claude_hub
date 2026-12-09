"""Tier-aware provider, model, effort, and fast resolution for Hub subagents."""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Dict, Optional, Tuple

from ..models import AgentType, StreamModelOption
from ..models.subagent import SubagentCreate
from .agent_stream.providers.spec import all_specs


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
        spec = all_specs()[agent_type]
        model_keys = {spec.model_env_key, *spec.effort_env_keys}
        env = {**{k: v for k, v in target_env.items() if k not in model_keys}, **env}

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
            cand = CrossReviewCandidate(pref.provider, pref_model, pref.effort, env)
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
    candidate = CrossReviewCandidate(agent_type.value, model, effort, env)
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
            candidate = CrossReviewCandidate(agent_type.value, model, effort, env)
    from .agent_stream.providers.model_options import apply_provider_fast_env

    apply_provider_fast_env(agent_type, env, model=model, fast=fast)
    if is_candidate_quota_exhausted(candidate, quota_map):
        raise error_cls(503, "The requested subagent provider/model is quota-exhausted")
    return agent_type, model, effort, env
