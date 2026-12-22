"""Quota-aware cross-reviewer routing for Workspace tasks and Chat Goals.

Prefers an independent reviewer from a different model family or provider than
the worker that produced the implementation, while allowing a clean-context
same-model reviewer subagent/session as fallback and skipping quota-exhausted
targets when authoritative readings are available.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from typing import Awaitable, Callable, Literal, Mapping, Sequence

from claude_hub.models import (
    AgentType,
    ProviderQuota,
    QuotaLimit,
    SessionKind,
    StreamModelOption,
)
from claude_hub.models.goal_run import CrossReviewModelPreference
from claude_hub.models.schema_domains.runtime import REASONING_EFFORTS
from claude_hub.services import maso_discovery
from claude_hub.services.cross_reviewer_quota import (
    _MASO_VARIANT_SUFFIX_RE,
    _STALE_QUOTA_TRUST_MAX_AGE_SECONDS,
    _cursor_governing_limits,
    _is_limit_window_usable,
    _is_quota_reading_usable,
    _maso_limit_matches_model,
    canonical_maso_base_model,
    is_candidate_below_reserve,
    is_candidate_ineligible,
    is_candidate_quota_exhausted,
)
from claude_hub.services.env_preset_resolver import (
    EnvPresetNotFoundError,
    EnvPresetParseError,
    merge_priority_env,
    split_priority_env,
)
from claude_hub.services.local_runtime_settings import local_setting
from claude_hub.services.maso_discovery import discover_maso_service

logger = logging.getLogger(__name__)

DEFAULT_ARGON_REVIEW_MODEL = local_setting("CLAUDE_HUB_REVIEW_MODEL_ARGON", "")
DEFAULT_ASTRA_REVIEW_MODEL = local_setting("CLAUDE_HUB_REVIEW_MODEL_ASTRA", "")
_ORIGINAL_DISCOVER_MASO_SERVICE = maso_discovery.discover_maso_service
_QUOTA_READ_TIMEOUT_SECONDS = 1.5
from claude_hub.services.cross_reviewer_models import (
    _DYNAMIC_MODEL_TOKENS,
    _EFFORT_PATTERN,
    _INTERNAL_TAB_ENV_KEYS,
    _LIGHTWEIGHT_REVIEW_MODEL_RE,
    _MODEL_VARIANT_SUFFIX_RE,
    _PROVIDER_MODEL_ENV_KEYS,
    _PROVIDER_PREFIX_RE,
    CrossReviewCandidate,
    CrossReviewerTarget,
    StrictReviewerTarget,
    _advertised_model_ids,
    _are_model_codes_distinct,
    _candidate_review_env,
    _explicit_agent_model,
    _model_vendor_architecture,
    _unpinned_default_matches_model,
    candidate_identity,
    canonical_model_family,
    is_heterogeneous_reviewer,
    is_lightweight_review_model,
    maso_model_family,
    resolve_active_maso_tab_model,
    resolve_active_tab_model,
    resolve_agent_model_family,
    resolve_candidate_variant,
    resolve_cursor_fast_model,
    resolve_vendor_architecture_family,
    sanitize_reviewer_env,
)

MasoProbeFn = Callable[
    [dict[str, str]],
    Awaitable[tuple[str, list[StreamModelOption], str | None]],
]


async def read_cached_quota_map() -> dict[str, ProviderQuota]:
    """Read cached provider quota non-blockingly for routing decisions."""
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS") != "1"
    ):
        return {}
    try:
        from claude_hub.services.provider_quota import read_provider_quota_best_effort

        return await read_provider_quota_best_effort(_QUOTA_READ_TIMEOUT_SECONDS)
    except Exception:
        logger.debug("Quota snapshot unavailable during cross-reviewer selection", exc_info=True)
        return {}


async def discover_priority_maso(
    maso_probe: MasoProbeFn | None = None, env: Mapping[str, str] | None = None
) -> tuple[str | None, list[StreamModelOption], str | None]:
    """Discover once per resolution, retaining the existing offline-test boundary."""
    if (
        maso_probe is None
        and os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS") != "1"
        and discover_maso_service is _ORIGINAL_DISCOVER_MASO_SERVICE
        and maso_discovery.discover_maso_service is _ORIGINAL_DISCOVER_MASO_SERVICE
    ):
        return None, [], None
    probe = maso_probe or (
        discover_maso_service
        if discover_maso_service is not _ORIGINAL_DISCOVER_MASO_SERVICE
        else maso_discovery.discover_maso_service
    )
    probe_env = {"MASO_BASE_URL": env["MASO_BASE_URL"]} if env and env.get("MASO_BASE_URL") else {}
    try:
        return await probe(probe_env)
    except Exception:
        logger.debug("Model priority discovery unavailable; trying CLI providers", exc_info=True)
        return None, [], None


def _live_maso_candidates(
    models: Sequence[str | StreamModelOption],
    base_url: str | None,
    *,
    lightweight: bool = False,
    exclude_lightweight: bool = False,
) -> list[CrossReviewCandidate]:
    if not base_url:
        return []
    ids = _advertised_model_ids(models)
    high_ids = set()
    lightweight_ids = {
        model
        for model in ids
        if any(tag in model.lower() for tag in ("flash", "fast", "mini", "lite"))
        or is_lightweight_review_model(model)
    }
    # Effort metadata can advertise a supported conventional variant without
    # spelling out its transport ID.
    for option in models:
        if isinstance(option, str):
            continue
        resolved = resolve_candidate_variant(
            CrossReviewCandidate("maso", option.id, "high"), models
        )
        if resolved and resolved.model:
            ids.add(resolved.model)
            high_ids.add(resolved.model)
            if (
                option.id in lightweight_ids
                or option.provider_model_id in lightweight_ids
                or is_lightweight_review_model(resolved.model)
            ):
                lightweight_ids.add(resolved.model)
    if lightweight:
        ids &= lightweight_ids
    elif exclude_lightweight:
        ids -= lightweight_ids
    ordered = sorted(
        ids,
        key=lambda model: (
            (
                0
                if model in high_ids
                or re.search(r"[_-](?:reasoning|thinking)[_-](?:high|xhigh|max)$", model, re.I)
                else 1
            ),
            0 if re.search(r"[_-](?:reasoning|thinking)", model, re.I) else 1,
            model,
        ),
    )
    return [
        CrossReviewCandidate("maso", model, env={"MASO_BASE_URL": base_url}) for model in ordered
    ]


def _available_cli_candidates(
    quotas: Mapping[str, ProviderQuota],
) -> list[CrossReviewCandidate]:
    from .agent_stream.native import native_provider_binary_available

    fallback = [
        CrossReviewCandidate(provider.value)
        for provider in (
            AgentType.CODEX,
            AgentType.CLAUDE,
            AgentType.CURSOR,
            AgentType.TRAEX,
            AgentType.ANTIGRAVITY,
        )
        if native_provider_binary_available(provider)
    ]

    def uncertainty(candidate: CrossReviewCandidate) -> bool:
        quota = quotas.get("codex" if candidate.provider == "traex" else candidate.provider)
        return not (
            quota and quota.available and not quota.stale and quota.state in {"within", "no_limit"}
        )

    return sorted(fallback, key=uncertainty)


def extract_resolved_fast(
    agent_type: AgentType,
    model: str | None,
    launch_env: Mapping[str, str] | None,
) -> bool:
    """Recover whether ``resolve_priority_target`` enabled Fast mode for the selected target."""
    from .agent_stream.providers.spec import get_spec

    spec = get_spec(agent_type)
    if spec.fast_env_key and launch_env:
        raw_val = str(launch_env.get(spec.fast_env_key) or "").strip().lower()
        if raw_val in {"1", "true", "yes", "on", "y"}:
            return True
    if agent_type == AgentType.CURSOR and model and model.strip().lower().endswith("-fast"):
        return True
    return False


async def resolve_priority_target(
    tier: Literal["primary", "lightweight"] = "primary",
    *,
    exclude_worker: tuple[AgentType, Mapping[str, str] | None] | None = None,
    maso_probe: MasoProbeFn | None = None,
    maso_env: Mapping[str, str] | None = None,
    quota_by_provider: Mapping[str, ProviderQuota] | None = None,
    allowed_agent_types: set[AgentType] | None = None,
) -> tuple[AgentType, str | None, str | None, dict[str, str]] | None:
    """Resolve automatic delegation, spending reserved quota only as a last resort."""
    from .agent_stream.native import (
        available_models_for,
        native_provider_binary_available,
    )
    from .agent_stream.providers.spec import get_spec
    from .cross_review_settings import read_subagent_settings

    settings = await asyncio.to_thread(read_subagent_settings)
    quotas = quota_by_provider if quota_by_provider is not None else await read_cached_quota_map()
    probe_env = (
        maso_env if maso_env is not None else (exclude_worker[1] if exclude_worker else None)
    )
    base_url, models, default_model = await discover_priority_maso(maso_probe, probe_env)
    cursor_models: list[StreamModelOption] | None = None

    async def configured(
        preferences: Sequence[CrossReviewModelPreference],
    ) -> list[CrossReviewCandidate]:
        nonlocal cursor_models
        result = []
        for pref in preferences:
            agent_type = AgentType(pref.provider)
            if agent_type == AgentType.MASO:
                if not base_url:
                    continue
            elif not native_provider_binary_available(agent_type):
                continue
            pref_fast = bool(getattr(pref, "fast", False))
            preset = (getattr(pref, "env_preset", None) or "").strip() or None
            base_env: dict[str, str] = (
                {"MASO_BASE_URL": base_url} if base_url and pref.provider == "maso" else {}
            )
            if preset:
                try:
                    base_env.update(await asyncio.to_thread(merge_priority_env, preset))
                except (EnvPresetNotFoundError, EnvPresetParseError) as exc:
                    # A stale/deleted preset only drops this routing entry; the
                    # remaining tiers stay usable and no preset text is logged.
                    logger.warning(
                        "subagent priority: skipping %s entry with unavailable env preset "
                        "%s: %s",
                        pref.provider,
                        preset,
                        exc,
                    )
                    continue
            candidate = CrossReviewCandidate(
                pref.provider,
                pref.model,
                pref.effort,
                base_env or None,
                fast=pref_fast,
                env_preset=preset,
            )
            catalog: Sequence[str | StreamModelOption] = models if pref.provider == "maso" else ()
            if pref.provider == "cursor" and (pref.effort or pref_fast):
                if cursor_models is None:
                    cursor_models = await available_models_for("cursor")
                catalog = cursor_models
            resolved = resolve_candidate_variant(candidate, catalog)
            if resolved is None:
                continue
            if pref.provider == "cursor" and pref_fast and resolved.model:
                resolved = CrossReviewCandidate(
                    resolved.provider,
                    resolve_cursor_fast_model(resolved.model, catalog),
                    resolved.effort,
                    resolved.env,
                    fast=True,
                    env_preset=resolved.env_preset,
                )
            if pref.provider == "maso":
                if not resolved.model:
                    resolved = CrossReviewCandidate(
                        "maso",
                        default_model,
                        env=resolved.env,
                        fast=resolved.fast,
                        env_preset=resolved.env_preset,
                    )
                if not resolved.model or (
                    models
                    and resolved.model not in _advertised_model_ids(models)
                    and not pref.effort
                ):
                    continue
            result.append(resolved)
        return result

    configured_candidates: list[CrossReviewCandidate] = []
    if tier == "lightweight":
        configured_candidates.extend(await configured(settings.lightweight_candidates))
    configured_candidates.extend(await configured(settings.preferred_candidates))

    fallback_candidates: list[CrossReviewCandidate] = []
    if tier == "lightweight":
        fallback_candidates.extend(_live_maso_candidates(models, base_url, lightweight=True))
    fallback_candidates.extend(_live_maso_candidates(models, base_url))
    fallback_candidates.extend(_available_cli_candidates(quotas))

    def _filter_and_partition(pool: Sequence[CrossReviewCandidate]) -> list[CrossReviewCandidate]:
        allowed_pool = [
            candidate
            for candidate in pool
            if not is_candidate_ineligible(candidate, quotas)
            and (
                allowed_agent_types is not None
                and AgentType(candidate.provider) in allowed_agent_types
                or (
                    allowed_agent_types is None and AgentType(candidate.provider) != AgentType.TRAEX
                )
            )
        ]
        allowed_pool.sort(
            key=lambda candidate: is_candidate_below_reserve(
                candidate, quotas, settings.quota_reserve_percent
            )
        )
        return allowed_pool

    # Explicitly configured tiers (Lightweight -> Primary) take precedence over
    # unconfigured discovery/CLI fallbacks; within each pool, healthy headroom
    # runs before below-reserve options.
    eligible = [
        *_filter_and_partition(configured_candidates),
        *_filter_and_partition(fallback_candidates),
    ]
    for candidate in eligible:
        agent_type = AgentType(candidate.provider)
        spec = get_spec(agent_type)
        launch_env = dict(candidate.env or {})
        if candidate.model and spec.model_env_key:
            launch_env[spec.model_env_key] = candidate.model
        if candidate.effort and spec.effort_env_keys:
            launch_env[spec.effort_env_keys[0]] = candidate.effort
        if candidate.fast:
            from .agent_stream.providers.model_options import apply_provider_fast_env

            apply_provider_fast_env(agent_type, launch_env, model=candidate.model, fast=True)
        if exclude_worker and not is_heterogeneous_reviewer(
            *exclude_worker,
            agent_type,
            launch_env,
            default_maso_model=default_model,
            reviewer_model=candidate.model,
        ):
            continue
        return agent_type, candidate.model, candidate.effort, launch_env
    return None


def _pick_family_model(
    models: Sequence[str | StreamModelOption],
    *,
    preferred_full_id: str,
    base_prefix: str,
    target_family: str,
) -> str | None:
    if not models:
        return preferred_full_id or None
    advertised = _advertised_model_ids(models)
    if preferred_full_id and (
        preferred_full_id in advertised
        or canonical_maso_base_model(preferred_full_id) in advertised
    ):
        return preferred_full_id
    family = [
        item for item in advertised if maso_model_family({"MASO_MODEL": item}) == target_family
    ]
    if preferred_full_id:
        # Preserve the historical sorted family fallback when the installation
        # supplies its preferred model but it is absent from the live catalog.
        return min(family, default=None)
    # Prefer an advertised high-effort variant, including variants advertised as
    # mode=default; never invent a model name the service did not return.
    return next(
        iter(
            sorted(
                family,
                key=lambda item: (
                    (0 if re.search(r"[_-](?:reasoning|thinking)[_-]high$", item, re.I) else 1),
                    0 if re.search(r"[_-](?:reasoning|thinking)$", item, re.I) else 1,
                    item,
                ),
            )
        ),
        None,
    )


def _pick_alternate_non_family_model(
    models: Sequence[str | StreamModelOption],
    excluded_family: str,
    *,
    excluded_arch: str = "",
    exclude_lightweight: bool = False,
) -> str | None:
    raw_candidates = sorted(_advertised_model_ids(models))
    if exclude_lightweight:
        non_light = [m for m in raw_candidates if not is_lightweight_review_model(m)]
        candidates = non_light if non_light else []
    else:
        candidates = raw_candidates
    preferred_tags = (
        "_reasoning_high",
        "-reasoning-high",
        "_reasoning",
        "-reasoning",
        "_thinking",
        "-thinking",
        "",
    )
    if excluded_arch:
        for preferred_tag in preferred_tags:
            for model_id in candidates:
                if preferred_tag and preferred_tag not in model_id:
                    continue
                if (
                    maso_model_family({"MASO_MODEL": model_id}) != excluded_family
                    and _model_vendor_architecture(model_id) != excluded_arch
                ):
                    return model_id
    for preferred_tag in preferred_tags:
        for model_id in candidates:
            if preferred_tag and preferred_tag not in model_id:
                continue
            if maso_model_family({"MASO_MODEL": model_id}) != excluded_family:
                return model_id
    return None


def select_cross_reviewer_candidates(
    parent_agent_type: AgentType,
    parent_env: Mapping[str, str] | None = None,
    *,
    maso_base_url: str | None = None,
    maso_models: Sequence[str | StreamModelOption] | None = None,
    default_maso_model: str | None = None,
    quota_by_provider: Mapping[str, ProviderQuota] | None = None,
    allow_same_model_fallback: bool = True,
    preferred_candidates: Sequence[CrossReviewModelPreference] | None = None,
    quota_reserve_percent: int | None = None,
    cursor_models: Sequence[str | StreamModelOption] = (),
) -> list[CrossReviewCandidate]:
    """Choose quota-filtered independent reviewer subagent candidates for ``parent_agent_type``.

    Heterogeneous models/providers come first; when ``allow_same_model_fallback`` is True,
    a clean-context same-model/same-provider subagent candidate is appended at the tail so
    independent review still proceeds when cross-providers are unavailable or over quota.
    """
    if quota_reserve_percent is None:
        from .cross_review_settings import read_subagent_settings

        quota_reserve_percent = read_subagent_settings().quota_reserve_percent
    env = sanitize_reviewer_env(parent_env)
    candidates: list[CrossReviewCandidate] = []
    model_seq: Sequence[str | StreamModelOption] = list(maso_models or [])
    parent_family = maso_model_family(env, default_model=default_maso_model)
    worker_arch = resolve_vendor_architecture_family(
        parent_agent_type,
        env,
        default_maso_model=default_maso_model,
    )

    def add_maso(preferred_base: str, preferred_variant: str, target_family: str) -> None:
        if not maso_base_url:
            return
        picked = _pick_family_model(
            model_seq,
            preferred_full_id=preferred_variant,
            base_prefix=preferred_base,
            target_family=target_family,
        )
        if not picked:
            return
        if not is_heterogeneous_reviewer(
            parent_agent_type,
            env,
            AgentType.MASO,
            {"MASO_MODEL": picked},
            default_maso_model=default_maso_model,
            reviewer_model=picked,
        ):
            return
        if any(c.provider == AgentType.MASO.value and c.model == picked for c in candidates):
            return
        candidates.append(
            CrossReviewCandidate(
                provider=AgentType.MASO.value,
                model=picked,
                env={"MASO_BASE_URL": maso_base_url},
            )
        )

    if worker_arch == "gemini":
        # Prefer cross-vendor / cross-architecture reviewers (GPT/Astra, Codex, Claude)
        # ahead of same-vendor Gemini variants so carbon/neon workers do not default to mild argon.
        add_maso("astra", DEFAULT_ASTRA_REVIEW_MODEL, "astra")
        if maso_base_url and model_seq and not candidates:
            alt = _pick_alternate_non_family_model(
                model_seq,
                parent_family or "argon",
                excluded_arch="gemini",
                exclude_lightweight=True,
            )
            if alt:
                candidates.append(
                    CrossReviewCandidate(
                        provider=AgentType.MASO.value,
                        model=alt,
                        env={"MASO_BASE_URL": maso_base_url},
                    )
                )
        if parent_agent_type not in {AgentType.CODEX, AgentType.TRAEX}:
            candidates.append(CrossReviewCandidate(provider=AgentType.CODEX.value, effort="high"))
        if parent_agent_type != AgentType.CLAUDE:
            candidates.append(CrossReviewCandidate(provider=AgentType.CLAUDE.value))
    elif parent_agent_type == AgentType.MASO:
        add_maso("gemini", DEFAULT_ARGON_REVIEW_MODEL, "argon")
        if parent_family not in {"astra", ""}:
            add_maso("astra", DEFAULT_ASTRA_REVIEW_MODEL, "astra")
        if maso_base_url and model_seq and not candidates:
            alt = _pick_alternate_non_family_model(
                model_seq,
                parent_family or "other",
                excluded_arch=worker_arch,
                exclude_lightweight=True,
            )
            if alt:
                candidates.append(
                    CrossReviewCandidate(
                        provider=AgentType.MASO.value,
                        model=alt,
                        env={"MASO_BASE_URL": maso_base_url},
                    )
                )
        candidates.append(CrossReviewCandidate(provider=AgentType.CODEX.value, effort="high"))
        candidates.append(CrossReviewCandidate(provider=AgentType.CLAUDE.value))
    elif parent_agent_type in {AgentType.CODEX, AgentType.TRAEX}:
        add_maso("gemini", DEFAULT_ARGON_REVIEW_MODEL, "argon")
        add_maso("astra", DEFAULT_ASTRA_REVIEW_MODEL, "astra")
        candidates.append(CrossReviewCandidate(provider=AgentType.CLAUDE.value))
    elif parent_agent_type == AgentType.CLAUDE:
        add_maso("gemini", DEFAULT_ARGON_REVIEW_MODEL, "argon")
        add_maso("astra", DEFAULT_ASTRA_REVIEW_MODEL, "astra")
        candidates.append(CrossReviewCandidate(provider=AgentType.CODEX.value, effort="high"))
    else:
        add_maso("gemini", DEFAULT_ARGON_REVIEW_MODEL, "argon")
        add_maso("astra", DEFAULT_ASTRA_REVIEW_MODEL, "astra")
        candidates.append(CrossReviewCandidate(provider=AgentType.CODEX.value, effort="high"))
        candidates.append(CrossReviewCandidate(provider=AgentType.CLAUDE.value))

    if allow_same_model_fallback and parent_agent_type != AgentType.TERMINAL:
        if parent_agent_type == AgentType.MASO:
            effective_maso_url = (maso_base_url or env.get("MASO_BASE_URL") or "").strip()
            same_model = str(env.get("MASO_MODEL") or default_maso_model or "").strip()
            if not same_model and model_seq:
                same_model = _pick_alternate_non_family_model(model_seq, "") or ""
            if (
                effective_maso_url
                and same_model
                and not any(
                    c.provider == AgentType.MASO.value and c.model == same_model for c in candidates
                )
            ):
                fallback_env = {k: v for k, v in env.items() if k != "MASO_MODEL"}
                fallback_env["MASO_BASE_URL"] = effective_maso_url
                candidates.append(
                    CrossReviewCandidate(
                        provider=AgentType.MASO.value,
                        model=same_model,
                        env=fallback_env,
                    )
                )
        elif not any(c.provider == parent_agent_type.value for c in candidates):
            fallback_effort = (
                "high"
                if parent_agent_type in {AgentType.CODEX, AgentType.TRAEX}
                and not any(k in env for k in ("CODEX_REASONING_EFFORT", "OPENAI_REASONING_EFFORT"))
                else None
            )
            candidates.append(
                CrossReviewCandidate(
                    provider=parent_agent_type.value,
                    effort=fallback_effort,
                    env=env or None,
                )
            )

    preferred_heterogeneous: list[CrossReviewCandidate] = []
    preferred_same: list[CrossReviewCandidate] = []
    for preference in preferred_candidates or []:
        if preference.provider == "maso":
            if not maso_base_url:
                continue
            candidate_env = {"MASO_BASE_URL": maso_base_url}
        else:
            candidate_env = {}
        pref_fast = bool(getattr(preference, "fast", False))
        preset = (getattr(preference, "env_preset", None) or "").strip() or None
        if preset:
            try:
                candidate_env.update(merge_priority_env(preset))
            except (EnvPresetNotFoundError, EnvPresetParseError) as exc:
                logger.warning(
                    "subagent priority: skipping %s candidate with unavailable env preset "
                    "%s: %s",
                    preference.provider,
                    preset,
                    exc,
                )
                continue
        candidate = resolve_candidate_variant(
            CrossReviewCandidate(
                preference.provider,
                preference.model,
                preference.effort,
                candidate_env or None,
                fast=pref_fast,
                env_preset=preset,
            ),
            (
                cursor_models
                if preference.provider == "cursor"
                else (model_seq if preference.provider == "maso" else ())
            ),
        )
        if candidate is None:
            continue
        if preference.provider == "cursor" and pref_fast and candidate.model:
            candidate = CrossReviewCandidate(
                candidate.provider,
                resolve_cursor_fast_model(candidate.model, cursor_models),
                candidate.effort,
                candidate.env,
                fast=True,
                env_preset=candidate.env_preset,
            )
        if candidate.provider == "maso" and not candidate.model and default_maso_model:
            candidate = CrossReviewCandidate(
                "maso",
                default_maso_model,
                env=candidate.env,
                fast=candidate.fast,
                env_preset=candidate.env_preset,
            )
        if (
            candidate.provider == "maso"
            and model_seq
            and candidate.model
            and not preference.effort
            and candidate.model not in _advertised_model_ids(model_seq)
        ):
            continue
        review_env = _candidate_review_env(candidate)
        if is_heterogeneous_reviewer(
            parent_agent_type,
            env,
            AgentType(preference.provider),
            review_env,
            default_maso_model=default_maso_model,
            reviewer_model=candidate.model,
        ):
            preferred_heterogeneous.append(candidate)
        elif allow_same_model_fallback:
            preferred_same.append(candidate)
    # Include non-lightweight live endpoints in a separate fallback tier so unconfigured
    # auto-discovered models never jump ahead of unexhausted user-configured preferences
    # or curated cross-vendor defaults.
    known_bases = {
        canonical_maso_base_model(c.model or "")
        for c in [*preferred_heterogeneous, *candidates]
        if c.provider == "maso"
    }
    discovered_maso = [
        c
        for c in _live_maso_candidates(model_seq, maso_base_url, exclude_lightweight=True)
        if canonical_maso_base_model(c.model or "") not in known_bases
    ]
    builtin_heterogeneous = [
        c
        for c in candidates
        if is_heterogeneous_reviewer(
            parent_agent_type,
            env,
            AgentType(c.provider),
            _candidate_review_env(c),
            default_maso_model=default_maso_model,
            reviewer_model=c.model,
        )
    ]
    discovered_heterogeneous = [
        c
        for c in discovered_maso
        if is_heterogeneous_reviewer(
            parent_agent_type,
            env,
            AgentType(c.provider),
            _candidate_review_env(c),
            default_maso_model=default_maso_model,
            reviewer_model=c.model,
        )
    ]
    same = (
        [c for c in candidates if c not in builtin_heterogeneous]
        if allow_same_model_fallback
        else []
    )

    def _arch_penalty(c: CrossReviewCandidate) -> tuple[int, int]:
        cand_arch = resolve_vendor_architecture_family(
            AgentType(c.provider),
            _candidate_review_env(c),
            model=c.model,
            default_maso_model=default_maso_model,
        )
        same_arch = 1 if (worker_arch and cand_arch and cand_arch == worker_arch) else 0
        mild_same_arch = (
            1 if (same_arch and maso_model_family({"MASO_MODEL": c.model or ""}) == "argon") else 0
        )
        return same_arch, mild_same_arch

    def _dedupe_and_rank_tier(
        items: Sequence[CrossReviewCandidate],
        seen_keys: set[tuple[str, str | None, str | None]],
        *,
        prefer_cross_arch: bool = False,
    ) -> list[CrossReviewCandidate]:
        filtered: list[CrossReviewCandidate] = []
        for candidate in items:
            key = candidate_identity(candidate)
            if key not in seen_keys and not is_candidate_ineligible(candidate, quota_by_provider):
                filtered.append(candidate)
                seen_keys.add(key)
        if prefer_cross_arch:
            return sorted(
                filtered,
                key=lambda c: (
                    is_candidate_below_reserve(c, quota_by_provider, quota_reserve_percent),
                    *_arch_penalty(c),
                ),
            )
        return sorted(
            filtered,
            key=lambda c: is_candidate_below_reserve(c, quota_by_provider, quota_reserve_percent),
        )

    seen: set[tuple[str, str | None, str | None]] = set()
    ranked_preferred = _dedupe_and_rank_tier(preferred_heterogeneous, seen)
    ranked_unconfigured = _dedupe_and_rank_tier(
        [*builtin_heterogeneous, *discovered_heterogeneous],
        seen,
        prefer_cross_arch=True,
    )
    ranked_same = (
        [
            *_dedupe_and_rank_tier(preferred_same, seen),
            *_dedupe_and_rank_tier(same, seen),
        ]
        if allow_same_model_fallback
        else []
    )
    return [*ranked_preferred, *ranked_unconfigured, *ranked_same]


def are_candidates_distinct_families(a: CrossReviewCandidate, b: CrossReviewCandidate) -> bool:
    type_a = AgentType(a.provider)
    type_b = AgentType(b.provider)
    env_a = _candidate_review_env(a)
    env_b = _candidate_review_env(b)
    explicit_a = bool(_explicit_agent_model(type_a, env_a, model=a.model))
    explicit_b = bool(_explicit_agent_model(type_b, env_b, model=b.model))
    fam_a = resolve_agent_model_family(type_a, env_a, model=a.model)
    fam_b = resolve_agent_model_family(type_b, env_b, model=b.model)
    return _are_model_codes_distinct(
        fam_a,
        explicit_a=explicit_a,
        fam_b=fam_b,
        explicit_b=explicit_b,
    )


class CrossReviewerUnavailableError(RuntimeError):
    """Raised when no eligible heterogeneous reviewer can be selected or spawned."""


async def resolve_cross_reviewer_targets(
    worker_agent_type: AgentType,
    worker_env: Mapping[str, str] | None = None,
    *,
    maso_probe: MasoProbeFn | None = None,
    quota_by_provider: Mapping[str, ProviderQuota] | None = None,
) -> list[CrossReviewerTarget]:
    """Resolve all eligible heterogeneous Chat reviewer targets in priority + reserve order."""
    env = dict(worker_env or {})
    from claude_hub.services.agent_stream.providers.spec import Surface, get_spec
    from claude_hub.services.cross_review_settings import read_subagent_settings

    settings = await asyncio.to_thread(read_subagent_settings)
    base_url: str | None = None
    models: list[StreamModelOption] = []
    default_model: str | None = None
    skip_maso_probe = (
        maso_probe is None
        and os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS") != "1"
        and discover_maso_service is _ORIGINAL_DISCOVER_MASO_SERVICE
        and maso_discovery.discover_maso_service is _ORIGINAL_DISCOVER_MASO_SERVICE
    )
    if not skip_maso_probe:
        if maso_probe is not None:
            probe = maso_probe
        elif discover_maso_service is not _ORIGINAL_DISCOVER_MASO_SERVICE:
            probe = discover_maso_service
        else:
            probe = maso_discovery.discover_maso_service

        probe_env: dict[str, str] = {}
        if env.get("MASO_BASE_URL"):
            probe_env["MASO_BASE_URL"] = env["MASO_BASE_URL"]

        try:
            base_url, models, default_model = await probe(probe_env)
        except Exception:
            logger.debug(
                "Local MASO service unavailable for heterogeneous cross-review; falling back",
                exc_info=True,
            )

    from .agent_stream.native import (
        available_models_for,
        native_provider_binary_available,
    )

    effective_quota = (
        dict(quota_by_provider) if quota_by_provider is not None else await read_cached_quota_map()
    )
    cursor_models: list[StreamModelOption] = []
    if any(
        pref.provider == "cursor" and (pref.effort or not canonical_model_family(pref.model))
        for pref in settings.preferred_candidates
    ) or native_provider_binary_available(AgentType.CURSOR):
        try:
            cursor_models = await available_models_for("cursor")
        except Exception:
            cursor_models = []

    worker_arch = resolve_vendor_architecture_family(
        worker_agent_type, env, default_maso_model=default_model
    )

    def _pin_cursor_fallback_model() -> str | None:
        worker_fam = resolve_agent_model_family(
            worker_agent_type, env, default_maso_model=default_model
        )
        if not worker_fam:
            return None
        hetero_opts: list[str] = []
        for opt in cursor_models:
            opt_id = str(getattr(opt, "id", opt) or "").strip()
            if not opt_id or is_lightweight_review_model(opt_id):
                continue
            if is_heterogeneous_reviewer(
                worker_agent_type,
                env,
                AgentType.CURSOR,
                {"CURSOR_MODEL": opt_id},
                default_maso_model=default_model,
                reviewer_model=opt_id,
            ):
                hetero_opts.append(opt_id)
        for opt_id in hetero_opts:
            if not worker_arch or _model_vendor_architecture(opt_id) != worker_arch:
                return opt_id
        if hetero_opts:
            return hetero_opts[0]
        for fallback_id in (
            "sonnet-4.6",
            "claude-4.6-sonnet",
            "gpt-5.4",
            "gemini-2.5-pro",
        ):
            if is_heterogeneous_reviewer(
                worker_agent_type,
                env,
                AgentType.CURSOR,
                {"CURSOR_MODEL": fallback_id},
                default_maso_model=default_model,
                reviewer_model=fallback_id,
            ) and (not worker_arch or _model_vendor_architecture(fallback_id) != worker_arch):
                return fallback_id
        for fallback_id in (
            "sonnet-4.6",
            "claude-4.6-sonnet",
            "gpt-5.4",
            "gemini-2.5-pro",
        ):
            if is_heterogeneous_reviewer(
                worker_agent_type,
                env,
                AgentType.CURSOR,
                {"CURSOR_MODEL": fallback_id},
                default_maso_model=default_model,
                reviewer_model=fallback_id,
            ):
                return fallback_id
        return None

    configured_only = select_cross_reviewer_candidates(
        worker_agent_type,
        env,
        maso_base_url=base_url,
        maso_models=models,
        default_maso_model=default_model,
        quota_by_provider=effective_quota,
        allow_same_model_fallback=False,
        preferred_candidates=settings.preferred_candidates,
        quota_reserve_percent=settings.quota_reserve_percent,
        cursor_models=cursor_models,
    )
    unconfigured_base = select_cross_reviewer_candidates(
        worker_agent_type,
        env,
        maso_base_url=base_url,
        maso_models=models,
        default_maso_model=default_model,
        quota_by_provider=effective_quota,
        allow_same_model_fallback=False,
        preferred_candidates=[],
        quota_reserve_percent=settings.quota_reserve_percent,
        cursor_models=cursor_models,
    )
    unconfigured_keys = {candidate_identity(c) for c in unconfigured_base}
    preferred_providers = {pref.provider for pref in settings.preferred_candidates}
    # Candidates produced solely by user preferred_candidates (or matching configured preferences)
    # stay strictly in Tier 1 ahead of unconfigured MASO/CLI fallbacks.
    configured_maso_families = {
        canonical_model_family(pref.model)
        for pref in settings.preferred_candidates
        if pref.provider == "maso" and pref.model
    }
    has_default_maso_pref = any(
        pref.provider == "maso" and not pref.model for pref in settings.preferred_candidates
    )
    tier1_configured: list[CrossReviewCandidate] = []
    tier2_unconfigured: list[CrossReviewCandidate] = []
    for c in configured_only:
        if c.provider != "maso" and c.provider not in preferred_providers:
            continue
        is_configured_item = c.provider in preferred_providers and (
            c.provider != "maso"
            or has_default_maso_pref
            or canonical_model_family(c.model) in configured_maso_families
            or candidate_identity(c) not in unconfigured_keys
        )
        if is_configured_item:
            tier1_configured.append(c)
        else:
            tier2_unconfigured.append(c)

    seen_targets: set[tuple[str, str | None, str | None]] = {
        candidate_identity(c) for c in [*tier1_configured, *tier2_unconfigured]
    }
    for raw_cli in _available_cli_candidates(effective_quota):
        cli_cand = raw_cli
        if cli_cand.provider == AgentType.CURSOR.value and not canonical_model_family(
            cli_cand.model
        ):
            pinned = _pin_cursor_fallback_model()
            if not pinned:
                continue
            cli_cand = CrossReviewCandidate(provider=cli_cand.provider, model=pinned)
        if candidate_identity(cli_cand) in seen_targets:
            continue
        if is_candidate_ineligible(cli_cand, effective_quota):
            continue
        seen_targets.add(candidate_identity(cli_cand))
        tier2_unconfigured.append(cli_cand)

    tier2_unconfigured.sort(
        key=lambda c: (
            is_candidate_below_reserve(c, effective_quota, settings.quota_reserve_percent),
            bool(
                worker_arch
                and resolve_vendor_architecture_family(
                    AgentType(c.provider),
                    _candidate_review_env(c),
                    model=c.model,
                    default_maso_model=default_model,
                )
                == worker_arch
            ),
        )
    )
    candidates = [*tier1_configured, *tier2_unconfigured]

    targets: list[CrossReviewerTarget] = []
    for cand in candidates:
        cand_type = AgentType(cand.provider)
        spec = get_spec(cand_type)
        if not spec.runs_on(Surface.MANAGED_CHAT):
            continue
        reviewer_env, env_preset = split_priority_env(sanitize_reviewer_env(cand.env))
        env_preset = cand.env_preset or env_preset
        if cand_type == AgentType.MASO:
            if not base_url or not cand.model:
                continue
            reviewer_env.setdefault("MASO_BASE_URL", base_url)
            reviewer_env["MASO_MODEL"] = cand.model
            if not is_heterogeneous_reviewer(
                worker_agent_type,
                env,
                AgentType.MASO,
                reviewer_env,
                default_maso_model=default_model,
                reviewer_model=cand.model,
            ):
                continue
            targets.append(
                CrossReviewerTarget(
                    agent_type=AgentType.MASO,
                    session_kind=SessionKind.CHAT,
                    env=reviewer_env,
                    default_maso_model=default_model,
                    env_preset=env_preset,
                )
            )
            continue

        if not native_provider_binary_available(cand_type):
            continue
        if cand.model and spec.model_env_key:
            reviewer_env[spec.model_env_key] = cand.model
        if cand.effort and spec.effort_env_keys:
            reviewer_env[spec.effort_env_keys[0]] = cand.effort
        if cand.fast:
            from .agent_stream.providers.model_options import apply_provider_fast_env

            apply_provider_fast_env(cand_type, reviewer_env, model=cand.model, fast=True)
        if is_heterogeneous_reviewer(
            worker_agent_type,
            env,
            cand_type,
            reviewer_env,
            default_maso_model=default_model,
            reviewer_model=cand.model,
        ):
            targets.append(
                CrossReviewerTarget(
                    agent_type=cand_type,
                    session_kind=SessionKind.CHAT,
                    env=reviewer_env,
                    default_maso_model=default_model,
                    env_preset=env_preset,
                )
            )

    return targets


async def resolve_cross_reviewer_target(
    worker_agent_type: AgentType,
    worker_env: Mapping[str, str] | None = None,
    *,
    maso_probe: MasoProbeFn | None = None,
    quota_by_provider: Mapping[str, ProviderQuota] | None = None,
) -> CrossReviewerTarget | None:
    """Resolve the top heterogeneous Chat reviewer target, or return None if unavailable."""
    has_non_maso_preference = False
    if (
        maso_probe is None
        and os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS") != "1"
        and discover_maso_service is _ORIGINAL_DISCOVER_MASO_SERVICE
        and maso_discovery.discover_maso_service is _ORIGINAL_DISCOVER_MASO_SERVICE
    ):
        from claude_hub.services.cross_review_settings import read_subagent_settings

        settings = await asyncio.to_thread(read_subagent_settings)
        has_non_maso_preference = any(
            pref.provider != AgentType.MASO.value for pref in settings.preferred_candidates
        )
        if not has_non_maso_preference:
            return None

    targets = await resolve_cross_reviewer_targets(
        worker_agent_type,
        worker_env,
        maso_probe=maso_probe,
        quota_by_provider=quota_by_provider,
    )
    return targets[0] if targets else None
