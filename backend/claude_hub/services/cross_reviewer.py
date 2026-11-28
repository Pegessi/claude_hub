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

from claude_hub.models import AgentType, ProviderQuota, SessionKind, StreamModelOption
from claude_hub.models.goal_run import CrossReviewModelPreference
from claude_hub.models.schema_domains.runtime import REASONING_EFFORTS
from claude_hub.services import maso_discovery
from claude_hub.services.local_runtime_settings import local_setting
from claude_hub.services.maso_discovery import discover_maso_service

logger = logging.getLogger(__name__)

DEFAULT_ARGON_REVIEW_MODEL = local_setting("CLAUDE_HUB_REVIEW_MODEL_ARGON", "")
DEFAULT_ASTRA_REVIEW_MODEL = local_setting("CLAUDE_HUB_REVIEW_MODEL_ASTRA", "")
_ORIGINAL_DISCOVER_MASO_SERVICE = maso_discovery.discover_maso_service
_QUOTA_READ_TIMEOUT_SECONDS = 1.5
_EFFORT_PATTERN = "|".join(sorted(REASONING_EFFORTS))
_MASO_VARIANT_SUFFIX_RE = re.compile(
    rf"(?:[_-]reasoning(?:[_-](?:{_EFFORT_PATTERN}))?"
    rf"|[_-]thinking(?:[_-](?:{_EFFORT_PATTERN}))?)$",
    re.IGNORECASE,
)
_INTERNAL_TAB_ENV_KEYS = frozenset(
    {
        "CLAUDE_HUB_TAB_ID",
        "CLAUDE_HUB_SUBAGENT_ID",
        "CLAUDE_HUB_SESSION_ID",
    }
)

MasoProbeFn = Callable[
    [dict[str, str]],
    Awaitable[tuple[str, list[StreamModelOption], str | None]],
]


@dataclass(frozen=True)
class CrossReviewerTarget:
    """Resolved heterogeneous reviewer launch configuration for Workspace tasks."""

    agent_type: AgentType
    session_kind: SessionKind
    env: dict[str, str]
    default_maso_model: str | None = None


@dataclass(frozen=True)
class CrossReviewCandidate:
    """One heterogeneous cross-review candidate in priority order."""

    provider: str
    model: str | None = None
    effort: str | None = None
    env: dict[str, str] | None = None


StrictReviewerTarget = CrossReviewCandidate


def maso_model_family(
    env: Mapping[str, str] | None,
    *,
    default_model: str | None = None,
) -> str:
    """Classify a MASO_MODEL string (or service default_model fallback) into a canonical model family."""
    raw = str((env or {}).get("MASO_MODEL") or default_model or "").strip().lower()
    if not raw:
        return ""
    if "argon" in raw or "gemini" in raw:
        return "argon"
    if "astra" in raw:
        return "astra"
    if "seed" in raw:
        return "seed"
    if "deepseek" in raw:
        return "deepseek"
    if "qwen" in raw:
        return "qwen"
    if "orange" in raw or "grape" in raw:
        return "orange"
    if "gpt" in raw:
        return "gpt"
    return raw.split("_", 1)[0].split("-", 1)[0]


def is_heterogeneous_reviewer(
    worker_agent_type: AgentType,
    worker_env: Mapping[str, str] | None,
    reviewer_agent_type: AgentType,
    reviewer_env: Mapping[str, str] | None,
    *,
    default_maso_model: str | None = None,
) -> bool:
    """Return True iff the reviewer uses a different provider or MASO model family than the worker."""
    if worker_agent_type != reviewer_agent_type:
        return True
    if worker_agent_type == AgentType.MASO and reviewer_agent_type == AgentType.MASO:
        worker_family = maso_model_family(worker_env, default_model=default_maso_model)
        reviewer_family = maso_model_family(reviewer_env, default_model=default_maso_model)
        if not worker_family or not reviewer_family:
            return False
        return worker_family != reviewer_family
    return False


def canonical_maso_base_model(model: str) -> str:
    """Strip reasoning/thinking effort variant suffixes without conflating distinct endpoints."""
    cleaned = model.strip().lower()
    if not cleaned:
        return ""
    return _MASO_VARIANT_SUFFIX_RE.sub("", cleaned)


def _maso_limit_matches_model(limit_label: str, limit_scope: str, model: str) -> bool:
    raw_model = model.strip().lower()
    if not raw_model:
        return False
    base_model = canonical_maso_base_model(raw_model)
    label = limit_label.strip().lower()
    scope = limit_scope.strip().lower()
    label_base = canonical_maso_base_model(label)
    scope_base = canonical_maso_base_model(scope)
    if label in {raw_model, base_model} or scope in {raw_model, base_model}:
        return True
    if base_model and (label_base == base_model or scope_base == base_model):
        return True
    return False


def is_candidate_quota_exhausted(
    candidate: CrossReviewCandidate,
    quota_by_provider: Mapping[str, ProviderQuota] | None,
) -> bool:
    """Return True only when an authoritative, non-stale reading shows the candidate is over quota."""
    if not quota_by_provider:
        return False
    provider = (candidate.provider or "").strip().lower()
    if provider in {"codex", "traex"}:
        quota = quota_by_provider.get("codex")
        if quota is None or quota.stale or not quota.available:
            return False
        if quota.state == "over":
            return True
        return any(limit.state == "over" for limit in (quota.limits or []))

    if provider == "maso":
        quota = quota_by_provider.get("maso")
        if quota is None or quota.stale or not quota.available:
            return False
        if quota.enforcing is False:
            return False
        if not quota.limits:
            return bool(quota.state == "over" and quota.enforcing is not False)
        if quota.enforcing is not True:
            return False
        raw_model = str(candidate.model or (candidate.env or {}).get("MASO_MODEL") or "").strip()
        if not raw_model:
            return False
        return any(
            limit.state == "over" and _maso_limit_matches_model(limit.label, limit.scope, raw_model)
            for limit in quota.limits
        )

    if provider == "antigravity":
        quota = quota_by_provider.get("antigravity")
        if quota is None or quota.stale or not quota.available:
            return False
        if not quota.limits:
            return quota.state == "over"
        raw_model = str(candidate.model or "").strip().lower()
        target_group = (
            "3p"
            if any(tag in raw_model for tag in ("claude", "gpt", "3p", "sonnet", "opus"))
            else "gemini"
        )
        for limit in quota.limits:
            if limit.state != "over":
                continue
            haystack = f"{limit.scope} {limit.label}".lower()
            if target_group == "gemini" and "gemini" in haystack:
                return True
            if target_group == "3p" and any(
                tag in haystack for tag in ("3p", "claude", "gpt", "third")
            ):
                return True
        return False

    quota = quota_by_provider.get(provider)
    if quota is not None and not quota.stale and quota.available and quota.enforcing is not False:
        if quota.state == "over":
            return True
        return any(limit.state == "over" for limit in (quota.limits or []))
    return False


def is_candidate_ineligible(
    candidate: CrossReviewCandidate,
    quota_by_provider: Mapping[str, ProviderQuota] | None,
) -> bool:
    """Return True when a candidate is authoritatively over quota or not configured."""
    if is_candidate_quota_exhausted(candidate, quota_by_provider):
        return True
    if not quota_by_provider:
        return False
    provider = (candidate.provider or "").strip().lower()
    lookup = "codex" if provider in {"codex", "traex"} else provider
    quota = quota_by_provider.get(lookup)
    if quota is not None and not quota.stale and quota.state == "not_configured":
        return True
    return False


def is_candidate_below_reserve(
    candidate: CrossReviewCandidate,
    quota_by_provider: Mapping[str, ProviderQuota] | None,
    reserve_percent: int = 15,
) -> bool:
    """Protect automatic headroom without treating stale/advisory data as a limit."""
    if is_candidate_ineligible(candidate, quota_by_provider):
        return True
    provider = candidate.provider
    quota = (quota_by_provider or {}).get("codex" if provider == "traex" else provider)
    if (
        quota is None
        or quota.stale
        or not quota.available
        or quota.enforcing is False
        or quota.state == "no_limit"
        or (provider == "maso" and quota.enforcing is not True)
    ):
        return False
    model = candidate.model or (candidate.env or {}).get("MASO_MODEL", "")
    for limit in quota.limits:
        if limit.state in {"no_limit", "unknown", "no_data"}:
            continue
        if provider == "maso" and not _maso_limit_matches_model(limit.label, limit.scope, model):
            continue
        if provider == "antigravity":
            third_party = any(
                tag in model.lower() for tag in ("claude", "gpt", "3p", "sonnet", "opus")
            )
            tags = ("3p", "claude", "gpt", "third") if third_party else ("gemini",)
            if not any(tag in f"{limit.scope} {limit.label}".lower() for tag in tags):
                continue
        # Quota ingestion normalizes used/remaining to percentages for every
        # provider; their ratio preserves the upstream headroom calculation.
        used, remaining = limit.used_percent, limit.remaining_percent
        if used is not None and remaining is not None and used + remaining > 0:
            if remaining / (used + remaining) * 100.0 < reserve_percent:
                return True
        elif remaining is not None:
            if remaining < reserve_percent:
                return True
        elif limit.state == "near" and reserve_percent > 0:
            return True
    return False


def sanitize_reviewer_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """Copy provider environment without parent tab/subagent identity markers."""
    if not env:
        return {}
    return {k: v for k, v in env.items() if k not in _INTERNAL_TAB_ENV_KEYS}


def resolve_active_maso_tab_model(tab_id: str | None) -> str | None:
    """Inspect active native provider transport for ``tab_id`` to read its live ``current_model()``."""
    if not tab_id:
        return None
    try:
        from .agent_stream.tailer import _TAILER_MANAGERS

        for manager in list(_TAILER_MANAGERS):
            direct = manager.get_tailer(tab_id)
            if direct is not None and getattr(direct, "native_transport", None) is not None:
                model_fn = getattr(direct.native_transport, "current_model", None)
                if callable(model_fn):
                    model = model_fn()
                    if isinstance(model, str) and model.strip():
                        return model.strip()
            tailers_fn = getattr(manager, "tailers", None)
            if not callable(tailers_fn):
                continue
            for tailer in tailers_fn():
                transport = getattr(tailer, "native_transport", None)
                if (
                    transport is None
                    or getattr(getattr(transport, "session", None), "tab_id", None) != tab_id
                ):
                    continue
                model_fn = getattr(transport, "current_model", None)
                if callable(model_fn):
                    model = model_fn()
                    if isinstance(model, str) and model.strip():
                        return model.strip()
    except Exception:
        logger.debug("Could not inspect active provider model for tab %s", tab_id, exc_info=True)
    return None


async def read_cached_quota_map() -> dict[str, ProviderQuota]:
    """Read cached provider quota non-blockingly for routing decisions."""
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS") != "1"
    ):
        return {}
    try:
        from claude_hub.services.provider_quota import read_provider_quota

        response = await asyncio.wait_for(
            read_provider_quota(refresh=False),
            timeout=_QUOTA_READ_TIMEOUT_SECONDS,
        )
        return {item.provider: item for item in response.providers}
    except Exception:
        logger.debug("Quota snapshot unavailable during cross-reviewer selection", exc_info=True)
        return {}


def _advertised_model_ids(models: Sequence[str | StreamModelOption]) -> set[str]:
    ids: set[str] = set()
    for option in models:
        if isinstance(option, str):
            if option.strip():
                ids.add(option.strip())
            continue
        if option.id:
            ids.add(option.id)
        if option.provider_model_id:
            ids.add(option.provider_model_id)
        for effort in option.supported_reasoning_efforts or []:
            if effort.provider_model_id:
                ids.add(effort.provider_model_id)
    return ids


def resolve_candidate_variant(
    candidate: CrossReviewCandidate, models: Sequence[str | StreamModelOption]
) -> CrossReviewCandidate | None:
    """Translate a base model plus effort to its advertised transport model ID."""
    if candidate.provider not in {"maso", "cursor"} or not candidate.effort:
        return candidate
    if not candidate.model:
        return None
    suffix = (
        f"_reasoning_{candidate.effort}" if candidate.provider == "maso" else f"-{candidate.effort}"
    )
    variant = candidate.model + suffix
    for option in models:
        if isinstance(option, str):
            continue
        option_ids = {option.id, option.provider_model_id}
        for advertised_effort in option.supported_reasoning_efforts or []:
            option_ids.add(
                advertised_effort.provider_model_id
                or (option.provider_model_id or option.id)
                + (
                    f"_reasoning_{advertised_effort.id}"
                    if candidate.provider == "maso"
                    else f"-{advertised_effort.id}"
                )
            )
        if candidate.model not in option_ids:
            continue
        for effort in option.supported_reasoning_efforts or []:
            if effort.id == candidate.effort:
                variant = (
                    effort.provider_model_id or (option.provider_model_id or option.id) + suffix
                )
                return CrossReviewCandidate(candidate.provider, variant, None, candidate.env)
    advertised = _advertised_model_ids(models)
    if variant not in advertised and candidate.model in advertised:
        base = (
            _MASO_VARIANT_SUFFIX_RE.sub("", candidate.model)
            if candidate.provider == "maso"
            else re.sub(rf"-(?:{_EFFORT_PATTERN})$", "", candidate.model)
        )
        variant = base + suffix
    if variant in advertised:
        return CrossReviewCandidate(candidate.provider, variant, None, candidate.env)
    return None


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
    models: Sequence[str | StreamModelOption], base_url: str | None, *, lightweight: bool = False
) -> list[CrossReviewCandidate]:
    if not base_url:
        return []
    ids = _advertised_model_ids(models)
    high_ids = set()
    lightweight_ids = {
        model
        for model in ids
        if any(tag in model.lower() for tag in ("flash", "fast", "mini", "lite"))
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
            if option.id in lightweight_ids or option.provider_model_id in lightweight_ids:
                lightweight_ids.add(resolved.model)
    if lightweight:
        ids &= lightweight_ids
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


def _available_cli_candidates(quotas: Mapping[str, ProviderQuota]) -> list[CrossReviewCandidate]:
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
    from .agent_stream.native import available_models_for, native_provider_binary_available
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
            candidate = CrossReviewCandidate(
                pref.provider,
                pref.model,
                pref.effort,
                {"MASO_BASE_URL": base_url} if base_url and pref.provider == "maso" else None,
            )
            catalog = models
            if pref.provider == "cursor" and pref.effort:
                if cursor_models is None:
                    cursor_models = await available_models_for("cursor")
                catalog = cursor_models
            resolved = resolve_candidate_variant(candidate, catalog)
            if resolved is None:
                continue
            if pref.provider == "maso":
                if not resolved.model:
                    resolved = CrossReviewCandidate("maso", default_model, env=resolved.env)
                if not resolved.model or (
                    models
                    and resolved.model not in _advertised_model_ids(models)
                    and not pref.effort
                ):
                    continue
            result.append(resolved)
        return result

    candidates: list[CrossReviewCandidate] = []
    if tier == "lightweight":
        candidates.extend(await configured(settings.lightweight_candidates))
        candidates.extend(_live_maso_candidates(models, base_url, lightweight=True))
    candidates.extend(await configured(settings.preferred_candidates))
    candidates.extend(_live_maso_candidates(models, base_url))

    candidates.extend(_available_cli_candidates(quotas))
    eligible = [
        candidate
        for candidate in candidates
        if not is_candidate_ineligible(candidate, quotas)
        and (
            allowed_agent_types is not None
            and AgentType(candidate.provider) in allowed_agent_types
            or (allowed_agent_types is None and AgentType(candidate.provider) != AgentType.TRAEX)
        )
    ]
    # Stable partition: an explicitly ordered tier wins within a health class,
    # but never consumes its reserve while any healthy option can run.
    eligible.sort(
        key=lambda candidate: is_candidate_below_reserve(
            candidate, quotas, settings.quota_reserve_percent
        )
    )
    for candidate in eligible:
        agent_type = AgentType(candidate.provider)
        spec = get_spec(agent_type)
        launch_env = dict(candidate.env or {})
        if candidate.model and spec.model_env_key:
            launch_env[spec.model_env_key] = candidate.model
        if candidate.effort and spec.effort_env_keys:
            launch_env[spec.effort_env_keys[0]] = candidate.effort
        if exclude_worker and not is_heterogeneous_reviewer(
            *exclude_worker, agent_type, launch_env, default_maso_model=default_model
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
    models: Sequence[str | StreamModelOption], excluded_family: str
) -> str | None:
    candidates = sorted(_advertised_model_ids(models))
    for preferred_tag in (
        "_reasoning_high",
        "-reasoning-high",
        "_reasoning",
        "-reasoning",
        "_thinking",
        "-thinking",
        "",
    ):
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
        if parent_agent_type == AgentType.MASO and parent_family:
            picked_family = maso_model_family({"MASO_MODEL": picked})
            if picked_family == parent_family:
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

    if parent_agent_type == AgentType.MASO:
        if parent_family == "argon":
            add_maso("astra", DEFAULT_ASTRA_REVIEW_MODEL, "astra")
            if maso_base_url and model_seq and not candidates:
                alt = _pick_alternate_non_family_model(model_seq, "argon")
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
        else:
            add_maso("gemini", DEFAULT_ARGON_REVIEW_MODEL, "argon")
            if parent_family not in {"astra", ""}:
                add_maso("astra", DEFAULT_ASTRA_REVIEW_MODEL, "astra")
            if maso_base_url and model_seq and not candidates:
                alt = _pick_alternate_non_family_model(model_seq, parent_family or "other")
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
        candidate = resolve_candidate_variant(
            CrossReviewCandidate(
                preference.provider, preference.model, preference.effort, candidate_env or None
            ),
            cursor_models if preference.provider == "cursor" else model_seq,
        )
        if candidate is None:
            continue
        if candidate.provider == "maso" and not candidate.model and default_maso_model:
            candidate = CrossReviewCandidate("maso", default_maso_model, env=candidate.env)
        if (
            candidate.provider == "maso"
            and model_seq
            and candidate.model
            and not preference.effort
            and candidate.model not in _advertised_model_ids(model_seq)
        ):
            continue
        review_env = {**candidate_env, "MASO_MODEL": candidate.model or ""}
        if is_heterogeneous_reviewer(
            parent_agent_type,
            env,
            AgentType(preference.provider),
            review_env,
            default_maso_model=default_maso_model,
        ):
            preferred_heterogeneous.append(candidate)
        elif allow_same_model_fallback:
            preferred_same.append(candidate)
    # Include all live endpoints, not only the historical family pair: another
    # endpoint may retain quota after both preferred review families run low.
    known_bases = {
        canonical_maso_base_model(c.model or "") for c in candidates if c.provider == "maso"
    }
    candidates.extend(
        c
        for c in _live_maso_candidates(model_seq, maso_base_url)
        if canonical_maso_base_model(c.model or "") not in known_bases
    )
    candidates.sort(key=lambda candidate: candidate.provider != "maso")
    heterogeneous = [
        c
        for c in candidates
        if is_heterogeneous_reviewer(
            parent_agent_type,
            env,
            AgentType(c.provider),
            {**(c.env or {}), "MASO_MODEL": c.model or ""},
            default_maso_model=default_maso_model,
        )
    ]
    same = [c for c in candidates if c not in heterogeneous] if allow_same_model_fallback else []
    result: list[CrossReviewCandidate] = []
    seen: set[tuple[str, str | None]] = set()
    for candidate in preferred_heterogeneous + heterogeneous + preferred_same + same:
        key = (candidate.provider, candidate.model)
        if key not in seen and not is_candidate_ineligible(candidate, quota_by_provider):
            result.append(candidate)
            seen.add(key)
    return sorted(
        result,
        key=lambda c: is_candidate_below_reserve(c, quota_by_provider, quota_reserve_percent),
    )


def are_candidates_distinct_families(a: CrossReviewCandidate, b: CrossReviewCandidate) -> bool:
    if a.provider != b.provider:
        return True
    if a.provider == "maso":
        left = maso_model_family({"MASO_MODEL": a.model or ""})
        right = maso_model_family({"MASO_MODEL": b.model or ""})
        return bool(left and right and left != right)
    return False


async def resolve_cross_reviewer_target(
    worker_agent_type: AgentType,
    worker_env: Mapping[str, str] | None = None,
    *,
    maso_probe: MasoProbeFn | None = None,
    quota_by_provider: Mapping[str, ProviderQuota] | None = None,
) -> CrossReviewerTarget | None:
    """Resolve a heterogeneous Chat reviewer target, or return None if unavailable.

    Select an advertised model from a different family when possible.
    """
    env = dict(worker_env or {})
    from claude_hub.services.agent_stream.providers.spec import Surface, get_spec
    from claude_hub.services.cross_review_settings import read_subagent_settings

    settings = await asyncio.to_thread(read_subagent_settings)
    has_non_maso_preference = any(
        pref.provider != AgentType.MASO.value for pref in settings.preferred_candidates
    )

    skip_maso_probe = (
        maso_probe is None
        and os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("CLAUDE_HUB_ENABLE_CROSS_REVIEW_PROBE_IN_TESTS") != "1"
        and discover_maso_service is _ORIGINAL_DISCOVER_MASO_SERVICE
        and maso_discovery.discover_maso_service is _ORIGINAL_DISCOVER_MASO_SERVICE
    )
    if skip_maso_probe and not has_non_maso_preference:
        return None

    base_url: str | None = None
    models: list[StreamModelOption] = []
    default_model: str | None = None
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

    effective_quota = (
        dict(quota_by_provider) if quota_by_provider is not None else await read_cached_quota_map()
    )
    cursor_models: list[StreamModelOption] = []
    if any(pref.provider == "cursor" and pref.effort for pref in settings.preferred_candidates):
        from .agent_stream.native import available_models_for

        cursor_models = await available_models_for("cursor")
    candidates = select_cross_reviewer_candidates(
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
    preferred_providers = {pref.provider for pref in settings.preferred_candidates}
    candidates = [
        c for c in candidates if c.provider == "maso" or c.provider in preferred_providers
    ]
    candidates.extend(_available_cli_candidates(effective_quota))
    candidates = [c for c in candidates if not is_candidate_ineligible(c, effective_quota)]
    candidates.sort(
        key=lambda c: is_candidate_below_reserve(c, effective_quota, settings.quota_reserve_percent)
    )
    from .agent_stream.native import native_provider_binary_available

    for cand in candidates:
        cand_type = AgentType(cand.provider)
        spec = get_spec(cand_type)
        if not spec.runs_on(Surface.MANAGED_CHAT):
            continue
        if cand_type == AgentType.MASO:
            if not base_url or not cand.model:
                continue
            reviewer_env = {
                "MASO_BASE_URL": base_url,
                "MASO_MODEL": cand.model,
            }
            if not is_heterogeneous_reviewer(
                worker_agent_type,
                env,
                AgentType.MASO,
                reviewer_env,
                default_maso_model=default_model,
            ):
                if worker_agent_type == AgentType.MASO and not maso_model_family(
                    env, default_model=default_model
                ):
                    return CrossReviewerTarget(
                        agent_type=AgentType.MASO,
                        session_kind=SessionKind.CHAT,
                        env=reviewer_env,
                        default_maso_model=default_model,
                    )
                continue
            return CrossReviewerTarget(
                agent_type=AgentType.MASO,
                session_kind=SessionKind.CHAT,
                env=reviewer_env,
                default_maso_model=default_model,
            )

        if not native_provider_binary_available(cand_type):
            continue
        reviewer_env = {}
        if cand.model and spec.model_env_key:
            reviewer_env[spec.model_env_key] = cand.model
        if cand.effort and spec.effort_env_keys:
            reviewer_env[spec.effort_env_keys[0]] = cand.effort
        if is_heterogeneous_reviewer(
            worker_agent_type,
            env,
            cand_type,
            reviewer_env,
            default_maso_model=default_model,
        ):
            return CrossReviewerTarget(
                agent_type=cand_type,
                session_kind=SessionKind.CHAT,
                env=reviewer_env,
                default_maso_model=default_model,
            )

    return None
