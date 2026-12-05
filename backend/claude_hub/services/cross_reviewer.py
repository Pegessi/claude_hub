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
    fast: bool = False


StrictReviewerTarget = CrossReviewCandidate


_PROVIDER_MODEL_ENV_KEYS: Mapping[AgentType, tuple[str, ...]] = {
    AgentType.CLAUDE: (
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    ),
    AgentType.CODEX: ("CODEX_MODEL", "OPENAI_MODEL"),
    AgentType.TRAEX: ("CODEX_MODEL", "TRAEX_MODEL", "OPENAI_MODEL"),
    AgentType.CURSOR: ("CURSOR_MODEL",),
    AgentType.ANTIGRAVITY: ("ANTIGRAVITY_MODEL",),
    AgentType.MASO: ("MASO_MODEL",),
}


_DYNAMIC_MODEL_TOKENS = frozenset({"auto", "default", "recommended"})
_PROVIDER_PREFIX_RE = re.compile(
    r"^(?:maso|cursor|claude|codex|traex|antigravity)[:/]\s*",
    re.IGNORECASE,
)
_MODEL_VARIANT_SUFFIX_RE = re.compile(
    rf"(?:\s*\((?:{_EFFORT_PATTERN})\)"
    rf"|[_-](?:reasoning|thinking)(?:[_-](?:{_EFFORT_PATTERN}|extra[_-]high))?"
    rf"|[_-](?:{_EFFORT_PATTERN}|extra[_-]high))+$",
    re.IGNORECASE,
)


def canonical_model_family(raw_model: str | None) -> str:
    """Normalize any provider's model ID to its concrete base model code without effort/fast suffixes."""
    raw = str(raw_model or "").strip().lower()
    if not raw or raw in _DYNAMIC_MODEL_TOKENS:
        return ""
    raw = _PROVIDER_PREFIX_RE.sub("", raw).strip()
    if raw.endswith("-fast"):
        raw = raw[:-5].strip(" _-")
    if not raw or raw in _DYNAMIC_MODEL_TOKENS:
        return ""
    normalized = _MODEL_VARIANT_SUFFIX_RE.sub("", raw).strip(" _-")
    if not normalized or normalized in _DYNAMIC_MODEL_TOKENS:
        return ""
    return normalized


def maso_model_family(
    env: Mapping[str, str] | None,
    *,
    default_model: str | None = None,
) -> str:
    """Classify a MASO_MODEL string (or service default_model fallback) into a MASO catalog bucket."""
    raw = canonical_model_family(str((env or {}).get("MASO_MODEL") or default_model or "").strip())
    if not raw:
        return ""
    if "neon" in raw:
        return "neon"
    if "carbon" in raw:
        return "carbon"
    if "argon" in raw or "gemini" in raw:
        return "argon"
    if "claude" in raw or any(tok in raw for tok in ("anthropic", "opus", "sonnet", "haiku")):
        return "claude"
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
    if "grok" in raw:
        return "grok"
    if "gpt" in raw or re.match(r"^o[134](?:[-_]|$)", raw):
        return "gpt"
    return raw.split("_", 1)[0].split("-", 1)[0]


def _explicit_agent_model(
    agent_type: AgentType,
    env: Mapping[str, str] | None = None,
    *,
    model: str | None = None,
    default_maso_model: str | None = None,
) -> str:
    explicit = str(model or "").strip()
    if not explicit and env:
        for key in _PROVIDER_MODEL_ENV_KEYS.get(agent_type, ()):
            candidate = str(env.get(key) or "").strip()
            if candidate:
                explicit = candidate
                break
    if not explicit and agent_type == AgentType.MASO and default_maso_model:
        explicit = default_maso_model.strip()
    return explicit


def resolve_agent_model_family(
    agent_type: AgentType,
    env: Mapping[str, str] | None = None,
    *,
    model: str | None = None,
    default_maso_model: str | None = None,
) -> str:
    """Resolve a provider-agnostic canonical model code from explicit model, env, or single-vendor defaults."""
    explicit = _explicit_agent_model(
        agent_type,
        env,
        model=model,
        default_maso_model=default_maso_model,
    )
    if explicit:
        return canonical_model_family(explicit)
    if agent_type == AgentType.CLAUDE:
        return "claude"
    if agent_type in {AgentType.CODEX, AgentType.TRAEX}:
        return "gpt"
    if agent_type == AgentType.ANTIGRAVITY:
        return "argon"
    return ""


def _unpinned_default_matches_model(default_family: str, model_code: str) -> bool:
    if default_family == "claude":
        return "claude" in model_code or any(
            tok in model_code for tok in ("anthropic", "opus", "sonnet", "haiku")
        )
    if default_family == "gpt":
        return "astra" not in model_code and (
            "gpt" in model_code or bool(re.match(r"^o[134](?:[-_]|$)", model_code))
        )
    if default_family == "argon":
        return "argon" in model_code
    return False


def _are_model_codes_distinct(
    fam_a: str,
    *,
    explicit_a: bool,
    fam_b: str,
    explicit_b: bool,
) -> bool:
    if not fam_a or not fam_b or fam_a == fam_b:
        return False
    if not explicit_a and _unpinned_default_matches_model(fam_a, fam_b):
        return False
    if not explicit_b and _unpinned_default_matches_model(fam_b, fam_a):
        return False
    return True


def _candidate_review_env(candidate: CrossReviewCandidate) -> dict[str, str]:
    from .agent_stream.providers.spec import get_spec

    review_env = dict(candidate.env or {})
    if candidate.model:
        try:
            spec = get_spec(AgentType(candidate.provider))
        except ValueError:
            spec = None
        if spec is not None and spec.model_env_key:
            review_env[spec.model_env_key] = candidate.model
        elif candidate.provider == "maso":
            review_env["MASO_MODEL"] = candidate.model
    return review_env


def is_heterogeneous_reviewer(
    worker_agent_type: AgentType,
    worker_env: Mapping[str, str] | None,
    reviewer_agent_type: AgentType,
    reviewer_env: Mapping[str, str] | None,
    *,
    default_maso_model: str | None = None,
    worker_model: str | None = None,
    reviewer_model: str | None = None,
) -> bool:
    """Return True iff the reviewer uses a demonstrably distinct normalized model code from the worker."""
    worker_explicit = bool(
        _explicit_agent_model(
            worker_agent_type,
            worker_env,
            model=worker_model,
            default_maso_model=default_maso_model,
        )
    )
    reviewer_explicit = bool(
        _explicit_agent_model(
            reviewer_agent_type,
            reviewer_env,
            model=reviewer_model,
            default_maso_model=default_maso_model,
        )
    )
    worker_family = resolve_agent_model_family(
        worker_agent_type,
        worker_env,
        model=worker_model,
        default_maso_model=default_maso_model,
    )
    reviewer_family = resolve_agent_model_family(
        reviewer_agent_type,
        reviewer_env,
        model=reviewer_model,
        default_maso_model=default_maso_model,
    )
    return _are_model_codes_distinct(
        worker_family,
        explicit_a=worker_explicit,
        fam_b=reviewer_family,
        explicit_b=reviewer_explicit,
    )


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
        limits_to_check = (
            _cursor_governing_limits(quota.limits)
            if provider == "cursor" and quota.limits
            else list(quota.limits or [])
        )
        if limits_to_check:
            return any(limit.state == "over" for limit in limits_to_check)
        if quota.state == "over":
            return True
    return False


def _cursor_governing_limits(limits: Sequence[QuotaLimit]) -> list[QuotaLimit]:
    """Return the Cursor limits that govern exhaustion and reserve headroom."""
    has_spend_headroom = any(
        lim.scope in {"spend_limit", "on_demand"}
        and lim.state != "over"
        and (lim.remaining_percent is None or lim.remaining_percent > 0)
        for lim in limits
    )
    filtered = [
        lim
        for lim in limits
        if (lim.scope != "team_pool" or lim.state == "over")
        and not (lim.scope == "included" and has_spend_headroom)
    ]
    return filtered or list(limits)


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
    limits_to_check = (
        _cursor_governing_limits(quota.limits)
        if provider == "cursor" and quota.limits
        else list(quota.limits)
    )
    for limit in limits_to_check:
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
    return resolve_active_tab_model(tab_id)


def resolve_active_tab_model(tab_id: str | None) -> str | None:
    """Inspect active native provider transport for ``tab_id`` to read its live concrete model ID."""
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
        from claude_hub.services.provider_quota import read_provider_quota_best_effort

        return await read_provider_quota_best_effort(_QUOTA_READ_TIMEOUT_SECONDS)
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
        if getattr(option, "fast_provider_model_id", None):
            ids.add(option.fast_provider_model_id)  # type: ignore[arg-type]
        for effort in option.supported_reasoning_efforts or []:
            if effort.provider_model_id:
                ids.add(effort.provider_model_id)
            if getattr(effort, "fast_provider_model_id", None):
                ids.add(effort.fast_provider_model_id)  # type: ignore[arg-type]
    return ids


def resolve_cursor_fast_model(
    model_id: str | None, models: Sequence[str | StreamModelOption]
) -> str | None:
    """Resolve a Cursor model ID to its advertised ``-fast`` variant without inventing slugs."""
    if not model_id or not model_id.strip():
        return model_id
    cleaned = model_id.strip()
    if cleaned.endswith("-fast"):
        return cleaned
    for option in models:
        if isinstance(option, str):
            continue
        if not getattr(option, "supports_fast", False):
            continue
        for effort in option.supported_reasoning_efforts or []:
            if cleaned in {
                effort.provider_model_id,
                effort.fast_provider_model_id,
                f"{option.id}-{effort.id}",
            }:
                return effort.fast_provider_model_id or cleaned
        if cleaned in {option.id, option.provider_model_id, option.fast_provider_model_id}:
            return option.fast_provider_model_id or cleaned
    advertised = _advertised_model_ids(models)
    if f"{cleaned}-fast" in advertised:
        return f"{cleaned}-fast"
    return cleaned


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
        option_ids = {
            option.id,
            option.provider_model_id,
            getattr(option, "fast_provider_model_id", None),
        }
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
            if getattr(advertised_effort, "fast_provider_model_id", None):
                option_ids.add(advertised_effort.fast_provider_model_id)
        if candidate.model not in option_ids:
            continue
        for effort in option.supported_reasoning_efforts or []:
            if effort.id == candidate.effort:
                variant = (
                    effort.provider_model_id or (option.provider_model_id or option.id) + suffix
                )
                return CrossReviewCandidate(
                    candidate.provider, variant, None, candidate.env, fast=candidate.fast
                )
    advertised = _advertised_model_ids(models)
    if variant not in advertised and candidate.model in advertised:
        base = (
            _MASO_VARIANT_SUFFIX_RE.sub("", candidate.model)
            if candidate.provider == "maso"
            else re.sub(rf"-(?:{_EFFORT_PATTERN})$", "", candidate.model)
        )
        variant = base + suffix
    if variant in advertised:
        return CrossReviewCandidate(
            candidate.provider, variant, None, candidate.env, fast=candidate.fast
        )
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
    models: Sequence[str | StreamModelOption],
    base_url: str | None,
    *,
    lightweight: bool = False,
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
            candidate = CrossReviewCandidate(
                pref.provider,
                pref.model,
                pref.effort,
                {"MASO_BASE_URL": base_url} if base_url and pref.provider == "maso" else None,
                fast=pref_fast,
            )
            catalog = models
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
                )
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
        if parent_agent_type == AgentType.MASO and not is_heterogeneous_reviewer(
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
        pref_fast = bool(getattr(preference, "fast", False))
        candidate = resolve_candidate_variant(
            CrossReviewCandidate(
                preference.provider,
                preference.model,
                preference.effort,
                candidate_env or None,
                fast=pref_fast,
            ),
            cursor_models if preference.provider == "cursor" else model_seq,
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
            )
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
            _candidate_review_env(c),
            default_maso_model=default_maso_model,
            reviewer_model=c.model,
        )
    ]
    same = [c for c in candidates if c not in heterogeneous] if allow_same_model_fallback else []

    def _dedupe_and_rank_reserve(
        items: Sequence[CrossReviewCandidate],
        seen_keys: set[tuple[str, str | None]],
    ) -> list[CrossReviewCandidate]:
        filtered: list[CrossReviewCandidate] = []
        for candidate in items:
            key = (candidate.provider, candidate.model)
            if key not in seen_keys and not is_candidate_ineligible(candidate, quota_by_provider):
                filtered.append(candidate)
                seen_keys.add(key)
        return sorted(
            filtered,
            key=lambda c: is_candidate_below_reserve(c, quota_by_provider, quota_reserve_percent),
        )

    seen: set[tuple[str, str | None]] = set()
    ranked_heterogeneous = _dedupe_and_rank_reserve(
        [*preferred_heterogeneous, *heterogeneous], seen
    )
    ranked_same = (
        _dedupe_and_rank_reserve([*preferred_same, *same], seen)
        if allow_same_model_fallback
        else []
    )
    return [*ranked_heterogeneous, *ranked_same]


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

    def _pin_cursor_fallback_model() -> str | None:
        worker_fam = resolve_agent_model_family(
            worker_agent_type, env, default_maso_model=default_model
        )
        if not worker_fam:
            return None
        for opt in cursor_models:
            opt_id = str(getattr(opt, "id", opt) or "").strip()
            if is_heterogeneous_reviewer(
                worker_agent_type,
                env,
                AgentType.CURSOR,
                {"CURSOR_MODEL": opt_id},
                default_maso_model=default_model,
                reviewer_model=opt_id,
            ):
                return opt_id
        for fallback_id in (
            "sonnet-4.6",
            "claude-4.6-sonnet",
            "gemini-2.5-pro",
            "gpt-5.4",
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
    seen_targets: set[tuple[str, str | None]] = {(c.provider, c.model) for c in candidates}
    cli_fallbacks: list[CrossReviewCandidate] = []
    for raw_cli in _available_cli_candidates(effective_quota):
        cli_cand = raw_cli
        if cli_cand.provider == AgentType.CURSOR.value and not canonical_model_family(
            cli_cand.model
        ):
            pinned = _pin_cursor_fallback_model()
            if not pinned:
                continue
            cli_cand = CrossReviewCandidate(provider=cli_cand.provider, model=pinned)
        if (cli_cand.provider, cli_cand.model) in seen_targets:
            continue
        if is_candidate_ineligible(cli_cand, effective_quota):
            continue
        seen_targets.add((cli_cand.provider, cli_cand.model))
        cli_fallbacks.append(cli_cand)
    candidates.extend(cli_fallbacks)
    candidates.sort(
        key=lambda c: is_candidate_below_reserve(c, effective_quota, settings.quota_reserve_percent)
    )

    targets: list[CrossReviewerTarget] = []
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
                reviewer_model=cand.model,
            ):
                continue
            targets.append(
                CrossReviewerTarget(
                    agent_type=AgentType.MASO,
                    session_kind=SessionKind.CHAT,
                    env=reviewer_env,
                    default_maso_model=default_model,
                )
            )
            continue

        if not native_provider_binary_available(cand_type):
            continue
        reviewer_env = {}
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
