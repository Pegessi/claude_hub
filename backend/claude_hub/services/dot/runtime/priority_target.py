"""Priority-routing helpers for Dot delegate launches.

Kept separate from ``work.py`` so the Dot runtime module stays within the
backend line budget; ``work`` re-exports both names for callers and tests.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal, Optional

logger = logging.getLogger(__name__)


async def _resolve_default_delegate_target(
    *,
    readonly: bool = False,
    remote: bool = False,
    maso_env: Optional[dict[str, str]] = None,
) -> tuple[str, Optional[str], Optional[str], Optional[bool], dict[str, str]]:
    """Resolve default worker (agent_type, model, effort, fast, launch_env) via two-tier priority routing.

    Falls back to ``('codex', None, None, None, {})``. ``launch_env`` carries the
    priority entry's resolved env preset variables plus the preset marker so the
    caller can recover the saved preset id for the launched session.
    """
    from claude_hub.models import AgentType
    from claude_hub.services.cross_review_settings import read_subagent_settings
    from claude_hub.services.cross_reviewer import (
        CrossReviewCandidate,
        extract_resolved_fast,
        is_candidate_below_reserve,
        is_candidate_ineligible,
        read_cached_quota_map,
        resolve_priority_target,
    )

    try:
        settings = await asyncio.to_thread(read_subagent_settings)
        quotas = await read_cached_quota_map()
    except Exception:
        logger.debug(
            "Priority routing unavailable for dot delegate; falling back to codex",
            exc_info=True,
        )
        return "codex", None, None, None, {}

    has_configured_tier = bool(settings.lightweight_candidates or settings.preferred_candidates)
    codex_below_reserve = is_candidate_below_reserve(
        CrossReviewCandidate("codex"),
        quotas,
        settings.quota_reserve_percent,
    )
    if has_configured_tier or codex_below_reserve:
        tier: Literal["primary", "lightweight"] = "lightweight" if readonly else "primary"
        allowed = (
            {AgentType.CLAUDE, AgentType.CODEX, AgentType.CURSOR}
            if remote
            else {
                AgentType.CLAUDE,
                AgentType.CODEX,
                AgentType.CURSOR,
                AgentType.MASO,
                AgentType.ANTIGRAVITY,
            }
        )
        resolved = await resolve_priority_target(
            tier,
            maso_env=maso_env,
            quota_by_provider=quotas,
            allowed_agent_types=allowed,
        )
        if resolved is not None:
            agent_type, resolved_model, resolved_effort, r_env = resolved
            r_fast = extract_resolved_fast(agent_type, resolved_model, r_env)
            return (
                str(agent_type.value),
                resolved_model,
                resolved_effort,
                (True if r_fast else None),
                dict(r_env),
            )
        if is_candidate_ineligible(CrossReviewCandidate("codex"), quotas):
            raise ValueError(
                "No eligible automatic provider available (all configured/installed providers are over quota or unconfigured)."
            )
    return "codex", None, None, None, {}


async def _infer_delegate_agent_from_model(
    raw_model: str,
    *,
    readonly: bool = False,
    remote: bool = False,
    maso_env: Optional[dict[str, str]] = None,
) -> str:
    """Infer the provider for a model-only ``dot delegate --model`` call before falling back to codex."""
    from claude_hub.models import AgentType
    from claude_hub.services.agent_stream.native import (
        cached_model_catalog_for,
        native_provider_binary_available,
    )
    from claude_hub.services.cross_review_settings import read_subagent_settings
    from claude_hub.services.cross_reviewer import (
        _advertised_model_ids,
        canonical_model_family,
        discover_priority_maso,
    )

    cleaned = raw_model.strip()
    if not cleaned:
        return "codex"
    lowered = cleaned.lower()
    allowed = (
        {AgentType.CLAUDE, AgentType.CODEX, AgentType.CURSOR}
        if remote
        else {
            AgentType.CLAUDE,
            AgentType.CODEX,
            AgentType.CURSOR,
            AgentType.MASO,
            AgentType.ANTIGRAVITY,
        }
    )

    for sep in (":", "/"):
        if sep in lowered:
            prefix, rest = lowered.split(sep, 1)
            try:
                prefixed_agent = AgentType(prefix.strip())
            except ValueError:
                prefixed_agent = None
            if prefixed_agent is not None and prefixed_agent in allowed and rest.strip():
                return str(prefixed_agent.value)

    base_url: str | None = None
    maso_models: list[Any] = []
    if AgentType.MASO in allowed:
        try:
            base_url, maso_models, _ = await discover_priority_maso(env=maso_env)
        except Exception:
            base_url, maso_models = None, []

    def _provider_usable(agent_type: AgentType) -> bool:
        if agent_type not in allowed:
            return False
        if agent_type == AgentType.MASO:
            return bool(base_url)
        return native_provider_binary_available(agent_type)

    preferences: list[Any] = []
    try:
        settings = await asyncio.to_thread(read_subagent_settings)
        preferences = (
            [*settings.lightweight_candidates, *settings.preferred_candidates]
            if readonly
            else [*settings.preferred_candidates, *settings.lightweight_candidates]
        )
    except Exception:
        preferences = []

    # 1. Exact or variant match against user's configured priority preferences.
    for pref in preferences:
        try:
            p_type = AgentType(pref.provider)
        except ValueError:
            continue
        if not pref.model or not _provider_usable(p_type):
            continue
        pref_model_low = pref.model.strip().lower()
        variants = {pref_model_low}
        if pref.effort:
            eff = pref.effort.strip().lower()
            if pref.provider == "maso":
                variants.add(f"{pref_model_low}_reasoning_{eff}")
            elif pref.provider == "cursor":
                variants.add(f"{pref_model_low}-{eff}")
                variants.add(f"{pref_model_low}-{eff}-fast")
        if getattr(pref, "fast", False) and pref.provider == "cursor":
            variants.add(f"{pref_model_low}-fast")
        if lowered in variants:
            return str(p_type.value)

    # 2. Live/cached provider catalogs.
    if AgentType.MASO in allowed and base_url and maso_models:
        maso_ids = {item.lower() for item in _advertised_model_ids(maso_models)}
        if lowered in maso_ids:
            return str(AgentType.MASO.value)

    for cli_type in (
        AgentType.CLAUDE,
        AgentType.CODEX,
        AgentType.ANTIGRAVITY,
        AgentType.CURSOR,
    ):
        if not _provider_usable(cli_type):
            continue
        cat_options = cached_model_catalog_for(str(cli_type.value), trigger_refresh=False).options
        cat_ids = {item.lower() for item in _advertised_model_ids(cat_options)}
        if lowered in cat_ids:
            return str(cli_type.value)

    # 3. Canonical base model family match against configured priority preferences.
    target_family = canonical_model_family(cleaned)
    if target_family:
        for pref in preferences:
            try:
                p_type = AgentType(pref.provider)
            except ValueError:
                continue
            if not pref.model or not _provider_usable(p_type):
                continue
            if canonical_model_family(pref.model) == target_family:
                return str(p_type.value)

    # 4. Unambiguous transport-specific naming conventions before legacy codex fallback.
    if "_reasoning_" in lowered and _provider_usable(AgentType.MASO):
        return str(AgentType.MASO.value)
    if lowered.startswith("claude-") and _provider_usable(AgentType.CLAUDE):
        return str(AgentType.CLAUDE.value)
    return "codex"
