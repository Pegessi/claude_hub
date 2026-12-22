"""Model-aware context window, pricing cliff, and prompt-cache TTL profiles.

Provides a lightweight, dependency-free registry consumed by efficiency tracking
and main-chat banner evaluation so 1M-window models and tiered-pricing boundaries
(Gemini 200K, OpenAI/Codex 272K) are evaluated accurately instead of using one
hardcoded threshold.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping, Optional

DEFAULT_CONTEXT_WINDOW = 200_000
DEFAULT_CACHE_TTL_SECONDS = 1200.0
DEFAULT_AUTO_COMPACT_RATIO = 0.85

# Env var lookup order for resolving a tab's configured model when no live
# transport is attached or no turn_completed model field was persisted yet.
_TAB_ENV_MODEL_KEYS = (
    "CLAUDE_MODEL",
    "ANTHROPIC_MODEL",
    "CODEX_MODEL",
    "TRAEX_MODEL",
    "MASO_MODEL",
    "ANTIGRAVITY_MODEL",
    "AGY_MODEL",
    "CURSOR_MODEL",
    "MODEL",
)

# Parse Claude major[.minor] version directly after model family token so a
# minor version like `4-5` or an 8-digit date suffix like `4-20250514` is never
# misclassified as Claude 5.x or 4.6+.
_CLAUDE_VERSION_RE = re.compile(
    r"(?:claude|opus|sonnet|haiku)(?:[-_/.](?:opus|sonnet|haiku))?"
    r"[-_/.](\d{1,2})(?:[.-](\d{1,2})(?=$|[-_/.@\[\s]))?(?=$|[-_/.@\[\s])"
)
# OpenAI / Codex GPT-5.6+ and GPT-6+ (30m prompt cache TTL).
_OPENAI_LONG_TTL_RE = re.compile(r"gpt-(?:5[.-](?:[6-9]|1\d)|[6-9])")


def _parse_claude_version(model_lower: str) -> Optional[tuple[int, int]]:
    match = _CLAUDE_VERSION_RE.search(model_lower)
    if match is None:
        return None
    major = int(match.group(1))
    minor = int(match.group(2)) if match.group(2) is not None else 0
    return (major, minor)


@dataclass(frozen=True)
class ModelContextProfile:
    """Context-window geometry and cache economics for one provider/model pair."""

    context_window: int = DEFAULT_CONTEXT_WINDOW
    price_cliff_tokens: Optional[int] = None
    cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS
    auto_compact_approx_ratio: float = DEFAULT_AUTO_COMPACT_RATIO
    model_family: str = "default"

    @property
    def effective_cap_tokens(self) -> int:
        """Lower of context window and pricing tier cliff (when one exists)."""
        if self.price_cliff_tokens is not None and self.price_cliff_tokens > 0:
            return min(self.context_window, self.price_cliff_tokens)
        return self.context_window


def infer_model_from_tab_env(
    env: Optional[Mapping[str, str]],
    agent_type: Optional[str] = None,
) -> Optional[str]:
    """Extract a configured model name from a tab's environment overrides."""
    if not isinstance(env, Mapping):
        return None
    agent = (agent_type or "").strip().lower()
    agent_specific: tuple[str, ...] = ()
    if agent == "claude":
        agent_specific = ("CLAUDE_MODEL", "ANTHROPIC_MODEL")
    elif agent in {"codex", "traex"}:
        agent_specific = ("CODEX_MODEL", "TRAEX_MODEL")
    elif agent == "maso":
        agent_specific = ("MASO_MODEL",)
    elif agent == "antigravity":
        agent_specific = ("ANTIGRAVITY_MODEL", "AGY_MODEL")
    elif agent == "cursor":
        agent_specific = ("CURSOR_MODEL",)
    for key in (*agent_specific, *_TAB_ENV_MODEL_KEYS):
        val = env.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _clean_positive_int(value: Optional[int]) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _clean_positive_float(value: Optional[float]) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    return None


def resolve_model_context_profile(
    agent_type: Optional[str] = None,
    model: Optional[str] = None,
    *,
    detected_context_window: Optional[int] = None,
    detected_cache_ttl_seconds: Optional[float] = None,
) -> ModelContextProfile:
    """Resolve context window, price cliff, and cache TTL for a session.

    Precedence:
    1. Explicit model identifier (handles MASO / Antigravity / Cursor routing
       across Gemini, Claude, and OpenAI model families).
    2. Runtime-detected hints (e.g. Codex ``model_context_window``, Claude
       ``cache_creation.ephemeral_1h_input_tokens > 0`` -> 3600s TTL).
    3. Provider default when model is omitted, or conservative default fallback
       (200K window, no cliff, 1200s TTL) for unknown custom gateways.
    """
    agent = (agent_type or "").strip().lower()
    m = (model or "").strip().lower()
    det_window = _clean_positive_int(detected_context_window)
    det_ttl = _clean_positive_float(detected_cache_ttl_seconds)

    # 1. Gemini 2.5 / 3 / 4 (Antigravity / MASO Gemini endpoints).
    is_gemini_model = "gemini" in m or (
        agent == "antigravity"
        and (not m or any(tok in m for tok in ("neon", "carbon", "helium", "hydrogen", "argon")))
    )
    if is_gemini_model:
        return ModelContextProfile(
            context_window=det_window or 1_000_000,
            price_cliff_tokens=200_000,
            cache_ttl_seconds=det_ttl or 1200.0,
            auto_compact_approx_ratio=0.80,
            model_family="gemini",
        )

    # 2. Claude family (Anthropic first-party & MASO/Cursor Claude routes).
    is_claude_model = any(tok in m for tok in ("claude", "opus", "sonnet", "haiku")) or (
        agent == "claude" and (not m or m == "default")
    )
    if is_claude_model:
        # Dynamic 1h TTL when ephemeral_1h_input_tokens > 0 was observed;
        # conservative 1200s otherwise so 1h subscribers are not alerted at 5m.
        ttl = det_ttl or 1200.0
        version = _parse_claude_version(m) if m else None
        if version is not None and version >= (4, 6):
            return ModelContextProfile(
                context_window=det_window or 1_000_000,
                price_cliff_tokens=None,
                cache_ttl_seconds=ttl,
                auto_compact_approx_ratio=0.92,
                model_family="claude",
            )
        if version is not None:
            has_1m = "1m" in m
            return ModelContextProfile(
                context_window=det_window or (1_000_000 if has_1m else 200_000),
                price_cliff_tokens=200_000,
                cache_ttl_seconds=ttl,
                auto_compact_approx_ratio=0.90,
                model_family="claude",
            )
        has_1m = "1m" in m
        return ModelContextProfile(
            context_window=det_window or (1_000_000 if has_1m else 200_000),
            price_cliff_tokens=None,
            cache_ttl_seconds=ttl,
            auto_compact_approx_ratio=0.90,
            model_family="claude",
        )

    # 3. OpenAI / Codex family (GPT-5/6, o1/o3/o4, codex default).
    is_openai_model = (
        m.startswith(("gpt-", "o1", "o3", "o4", "codex"))
        or "codex" in m
        or (agent in {"codex", "traex"} and not m)
    )
    if is_openai_model:
        if det_window is not None:
            window = det_window
        elif any(tag in m for tag in ("-sol", "-terra", "500k")):
            window = 500_000
        else:
            window = 272_000
        if det_ttl is not None:
            ttl = det_ttl
        elif _OPENAI_LONG_TTL_RE.search(m):
            ttl = 1800.0
        else:
            ttl = 600.0
        return ModelContextProfile(
            context_window=window,
            price_cliff_tokens=272_000,
            cache_ttl_seconds=ttl,
            auto_compact_approx_ratio=0.90,
            model_family="openai",
        )

    # 4. Conservative default fallback (unknown models / custom gateways).
    return ModelContextProfile(
        context_window=det_window or DEFAULT_CONTEXT_WINDOW,
        price_cliff_tokens=None,
        cache_ttl_seconds=det_ttl or DEFAULT_CACHE_TTL_SECONDS,
        auto_compact_approx_ratio=DEFAULT_AUTO_COMPACT_RATIO,
        model_family="default",
    )
