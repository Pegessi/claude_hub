"""Quota window evaluation helpers for Subagent Priority and Cross-Review routing."""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any, Mapping, Sequence

from claude_hub.models import ProviderQuota, QuotaLimit
from claude_hub.models.schema_domains.runtime import REASONING_EFFORTS

_EFFORT_PATTERN = "|".join(sorted(REASONING_EFFORTS))
_MASO_VARIANT_SUFFIX_RE = re.compile(
    rf"(?:[_-]reasoning(?:[_-](?:{_EFFORT_PATTERN}))?"
    rf"|[_-]thinking(?:[_-](?:{_EFFORT_PATTERN}))?)$",
    re.IGNORECASE,
)
_STALE_QUOTA_TRUST_MAX_AGE_SECONDS = 15 * 60.0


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


def _parse_iso_epoch(value: str | None) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _is_quota_reading_usable(quota: ProviderQuota | None, *, now: float | None = None) -> bool:
    """Return True when ``quota`` is fresh or within the trusted soft-TTL window.

    Quota is served stale-while-revalidate, so a reading that is not ``stale``
    can be a few minutes old: it is the value the provider last published while
    a newer probe runs. That is still the best evidence routing has — the
    alternative is probing a slow CLI inside a scheduling decision — and a
    window that has really rolled over is released by its own ``resets_at``
    check in ``_is_limit_window_usable`` rather than by the reading's age.
    """
    if quota is None or not quota.available:
        return False
    if not quota.stale:
        return True
    ts = now if now is not None else time.time()
    as_of_epoch = _parse_iso_epoch(quota.as_of)
    if as_of_epoch is None:
        return False
    return (ts - as_of_epoch) <= _STALE_QUOTA_TRUST_MAX_AGE_SECONDS


def _is_limit_window_usable(
    limit: QuotaLimit,
    *,
    quota_stale: bool = False,
    now: float | None = None,
) -> bool:
    """Return True when ``limit`` describes an active quota window whose reset is still ahead."""
    if getattr(limit, "stale", False):
        return False
    ts = now if now is not None else time.time()
    resets_epoch = _parse_iso_epoch(limit.resets_at)
    if resets_epoch is not None and resets_epoch <= ts:
        return False
    if quota_stale and resets_epoch is None:
        return False
    return True


def _cursor_governing_limits(
    limits: Sequence[QuotaLimit],
    *,
    quota_stale: bool = False,
    now: float | None = None,
) -> list[QuotaLimit]:
    """Return the Cursor limits that govern exhaustion and reserve headroom."""
    has_spend_headroom = any(
        lim.scope in {"spend_limit", "on_demand"}
        and _is_limit_window_usable(lim, quota_stale=quota_stale, now=now)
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


def _normalized_endpoint(value: str) -> str:
    return value.strip().rstrip("/").lower()


def _provider_default_endpoints(provider: str) -> dict[str, str]:
    """Default endpoint env values for a provider, as declared by its spec."""
    try:
        from claude_hub.models import AgentType

        from .agent_stream.providers.spec import get_spec

        spec = get_spec(AgentType(provider))
    except Exception:
        return {}
    auth = getattr(spec, "auth", None)
    keys = tuple(getattr(auth, "endpoint_env_names", ()) or ())
    default = str(getattr(auth, "default_endpoint", "") or "")
    defaults = {key: default for key in keys if default}
    if provider == "claude":
        from .terminal_runtime.defaults import DEFAULT_CLAUDE_LAUNCH_ENV

        defaults.update(
            {key: value for key, value in DEFAULT_CLAUDE_LAUNCH_ENV.items() if key in keys}
        )
    return defaults


def candidate_uses_custom_endpoint(candidate: Any) -> bool:
    """True when a priority env preset sends the provider to a non-default endpoint.

    Provider quota readings describe this deployment's own account budget. A
    saved preset that redirects a provider (typically Claude) to a third-party
    gateway has its own budget, so those readings must not mark the candidate
    exhausted or below reserve. Candidates without a preset never qualify: the
    discovered MASO endpoint differs from its spec default by design.
    """
    provider = str(getattr(candidate, "provider", "") or "").strip().lower()
    if not provider or not getattr(candidate, "env_preset", None):
        return False
    env = getattr(candidate, "env", None) or {}
    defaults = _provider_default_endpoints(provider)
    if not defaults:
        return False
    for key, expected in defaults.items():
        value = str(env.get(key) or "").strip()
        if not value:
            continue
        if _normalized_endpoint(value) != _normalized_endpoint(expected):
            return True
    return False


def is_candidate_quota_exhausted(
    candidate: Any,
    quota_by_provider: Mapping[str, ProviderQuota] | None,
) -> bool:
    """Return True when an active, recent reading shows the candidate's quota window is exhausted."""
    if not quota_by_provider:
        return False
    if candidate_uses_custom_endpoint(candidate):
        return False
    now = time.time()
    provider = (candidate.provider or "").strip().lower()
    if provider in {"codex", "traex"}:
        quota = quota_by_provider.get("codex")
        if not _is_quota_reading_usable(quota, now=now) or quota is None:
            return False
        if quota.limits:
            if any(
                limit.state == "over"
                and _is_limit_window_usable(limit, quota_stale=quota.stale, now=now)
                for limit in quota.limits
            ):
                return True
            if (
                not quota.stale
                and quota.state == "over"
                and not any(limit.state == "over" for limit in quota.limits)
            ):
                return True
            return False
        return not quota.stale and quota.state == "over"

    if provider == "maso":
        quota = quota_by_provider.get("maso")
        if not _is_quota_reading_usable(quota, now=now) or quota is None:
            return False
        if quota.enforcing is False:
            return False
        if not quota.limits:
            return bool(not quota.stale and quota.state == "over" and quota.enforcing is not False)
        if quota.enforcing is not True:
            return False
        raw_model = str(candidate.model or (candidate.env or {}).get("MASO_MODEL") or "").strip()
        if not raw_model:
            return False
        return any(
            limit.state == "over"
            and _is_limit_window_usable(limit, quota_stale=quota.stale, now=now)
            and _maso_limit_matches_model(limit.label, limit.scope, raw_model)
            for limit in quota.limits
        )

    if provider == "antigravity":
        quota = quota_by_provider.get("antigravity")
        if not _is_quota_reading_usable(quota, now=now) or quota is None:
            return False
        if not quota.limits:
            return not quota.stale and quota.state == "over"
        raw_model = (
            str(candidate.model or (candidate.env or {}).get("ANTIGRAVITY_MODEL") or "")
            .strip()
            .lower()
        )
        target_group = (
            "3p"
            if any(tag in raw_model for tag in ("claude", "gpt", "3p", "sonnet", "opus"))
            else "gemini"
        )
        for limit in quota.limits:
            if limit.state != "over" or not _is_limit_window_usable(
                limit, quota_stale=quota.stale, now=now
            ):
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
    if (
        _is_quota_reading_usable(quota, now=now)
        and quota is not None
        and quota.enforcing is not False
    ):
        limits_to_check = (
            _cursor_governing_limits(quota.limits, quota_stale=quota.stale, now=now)
            if provider == "cursor" and quota.limits
            else list(quota.limits or [])
        )
        if limits_to_check:
            if any(
                limit.state == "over"
                and _is_limit_window_usable(limit, quota_stale=quota.stale, now=now)
                for limit in limits_to_check
            ):
                return True
            if (
                not quota.stale
                and quota.state == "over"
                and not any(limit.state == "over" for limit in limits_to_check)
            ):
                return True
            return False
        if not quota.stale and quota.state == "over":
            return True
    return False


def is_candidate_ineligible(
    candidate: Any,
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
    candidate: Any,
    quota_by_provider: Mapping[str, ProviderQuota] | None,
    reserve_percent: int = 15,
) -> bool:
    """Protect automatic headroom across active windows, releasing windows past resets_at."""
    if is_candidate_ineligible(candidate, quota_by_provider):
        return True
    if candidate_uses_custom_endpoint(candidate):
        return False
    now = time.time()
    provider = (candidate.provider or "").strip().lower()
    quota = (quota_by_provider or {}).get("codex" if provider == "traex" else provider)
    if (
        not _is_quota_reading_usable(quota, now=now)
        or quota is None
        or quota.enforcing is False
        or quota.state == "no_limit"
        or (provider == "maso" and quota.enforcing is not True)
    ):
        return False
    model = (
        candidate.model
        or (candidate.env or {}).get("MASO_MODEL")
        or (candidate.env or {}).get("ANTIGRAVITY_MODEL")
        or ""
    )
    limits_to_check = (
        _cursor_governing_limits(quota.limits, quota_stale=quota.stale, now=now)
        if provider == "cursor" and quota.limits
        else list(quota.limits)
    )
    for limit in limits_to_check:
        if limit.state in {"no_limit", "unknown", "no_data"}:
            continue
        if not _is_limit_window_usable(limit, quota_stale=quota.stale, now=now):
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
