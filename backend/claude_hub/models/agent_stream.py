"""Structured agent-stream models (Layer B observation plane).

These provider-neutral records are normalized from agent CLI transcripts,
persisted per session, and exposed by the structured timeline API.
"""

import enum
from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from .schemas import AgentType, StreamCapabilities

__all__ = [
    "AgentStreamEvent",
    "AgentStreamEventType",
    "AgentStreamEventPage",
    "StreamCapabilities",
    "accumulate_provider_usage",
    "combine_turn_usage_breakdown",
    "diff_provider_usage",
    "normalize_provider_usage",
]

_USAGE_COUNT_KEYS = ("input", "cached", "cache_write", "output", "reasoning", "total")


def _clean_model_name(raw_model: Any) -> Optional[str]:
    if not isinstance(raw_model, str):
        return None
    cleaned = raw_model.strip()
    return cleaned if cleaned else None


def normalize_provider_usage(
    raw: Any, source: str, *, prefer_cumulative: bool = False
) -> Optional[Dict[str, Any]]:
    """Return the provider-neutral token accounting used by Goal runs and Token Usage.

    Provider releases have used both snake_case and camelCase and sometimes
    nest the counters below ``usage``/``tokenUsage``/``totalTokenUsage``.
    Unknown or malformed counters are ignored; an all-empty record is not
    useful and therefore returns ``None``.

    Input semantics across providers:
    - OpenAI / Codex / MASO report ``input_tokens`` / ``prompt_tokens`` as the
      total prompt tokens processed (including ``cached_tokens``).
    - Anthropic / Claude Code reports ``input_tokens`` as ONLY the uncached
      tail after the last cache breakpoint, alongside separate
      ``cache_read_input_tokens`` and ``cache_creation_input_tokens``.
      For Claude records we normalize ``input`` to the total input processed
      (``uncached + cache_read + cache_write``) so ``input`` and ``cached``
      have consistent semantics across every provider.
    """
    if not isinstance(raw, dict):
        return None
    top_model = _clean_model_name(raw.get("model") or raw.get("model_id") or raw.get("modelId"))
    candidate = raw
    token_usage = raw.get("tokenUsage")
    if isinstance(token_usage, dict):
        preferred_key = "total" if prefer_cumulative else "last"
        fallback_key = "last" if prefer_cumulative else "total"
        if isinstance(token_usage.get(preferred_key), dict):
            candidate = token_usage[preferred_key]
        elif isinstance(token_usage.get(fallback_key), dict):
            candidate = token_usage[fallback_key]
    info = raw.get("info")
    if isinstance(info, dict):
        preferred_info = "total_token_usage" if prefer_cumulative else "last_token_usage"
        fallback_info = "last_token_usage" if prefer_cumulative else "total_token_usage"
        if isinstance(info.get(preferred_info), dict):
            candidate = info[preferred_info]
        elif isinstance(info.get(fallback_info), dict):
            candidate = info[fallback_info]
    for _depth in range(3):
        nested = next(
            (
                candidate[key]
                for key in (
                    "usage",
                    "token_usage",
                    "tokenUsage",
                    "total_token_usage",
                    "totalTokenUsage",
                    "last_token_usage",
                    "lastTokenUsage",
                )
                if isinstance(candidate.get(key), dict)
            ),
            None,
        )
        if nested is None:
            break
        candidate = nested

    def count(*keys: str) -> int:
        for key in keys:
            value = candidate.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
        return 0

    raw_input = count(
        "input",
        "input_tokens",
        "inputTokens",
        "prompt_tokens",
        "promptTokens",
        "prompt",
    )
    cached_tokens = count(
        "cached",
        "cached_tokens",
        "cachedTokens",
        "cached_input_tokens",
        "cachedInputTokens",
        "cache_read_input_tokens",
        "cacheReadInputTokens",
        "cache_read_tokens",
        "cacheReadTokens",
    )
    cache_write_tokens = count(
        "cache_write",
        "cache_write_tokens",
        "cacheWriteTokens",
        "cache_write_input_tokens",
        "cacheWriteInputTokens",
        "cache_creation_input_tokens",
        "cacheCreationInputTokens",
    )
    output_tokens = count(
        "output",
        "output_tokens",
        "outputTokens",
        "completion_tokens",
        "completionTokens",
        "completion",
    )
    reasoning_tokens = count(
        "reasoning",
        "reasoning_tokens",
        "reasoningTokens",
        "reasoning_output_tokens",
        "reasoningOutputTokens",
        "thinking_tokens",
        "thinkingTokens",
    )
    total_tokens = count("total", "total_tokens", "totalTokens")

    # Anthropic/Claude reports uncached input_tokens separately from
    # cache_read_input_tokens and cache_creation_input_tokens. Convert to
    # total input tokens so `input` is always >= `cached + cache_write`.
    has_anthropic_cache_keys = any(
        key in candidate
        for key in (
            "cache_read_input_tokens",
            "cacheReadInputTokens",
            "cache_creation_input_tokens",
            "cacheCreationInputTokens",
        )
    )
    if source == "claude" and (
        (has_anthropic_cache_keys and "input" not in candidate) or cached_tokens > raw_input
    ):
        input_tokens = raw_input + cached_tokens + cache_write_tokens
    elif cached_tokens > raw_input:
        input_tokens = raw_input + cached_tokens + cache_write_tokens
    else:
        input_tokens = max(raw_input, cached_tokens + cache_write_tokens) if raw_input else 0

    if input_tokens or output_tokens:
        total_tokens = max(0, input_tokens - cached_tokens) + output_tokens
    if not any(
        (
            input_tokens,
            cached_tokens,
            cache_write_tokens,
            output_tokens,
            reasoning_tokens,
            total_tokens,
        )
    ):
        return None
    normalized: Dict[str, Any] = {
        "input": input_tokens,
        "cached": cached_tokens,
        "output": output_tokens,
        "reasoning": reasoning_tokens,
        "total": total_tokens,
        "source": source,
    }
    if cache_write_tokens > 0:
        normalized["cache_write"] = cache_write_tokens
    model = (
        _clean_model_name(
            candidate.get("model") or candidate.get("model_id") or candidate.get("modelId")
        )
        or top_model
    )
    if model is not None:
        normalized["model"] = model
    return normalized


def accumulate_provider_usage(
    target: Optional[Dict[str, Any]],
    addition: Optional[Dict[str, Any]],
    *,
    source: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Sum two normalized usage dicts into a fresh normalized usage dict."""
    if addition is None:
        return dict(target) if target is not None else None
    if target is None:
        result = dict(addition)
        if source:
            result["source"] = source
        return result
    merged_source = str(source or target.get("source") or addition.get("source") or "unknown")
    input_tokens = int(target.get("input", 0)) + int(addition.get("input", 0))
    cached_tokens = int(target.get("cached", 0)) + int(addition.get("cached", 0))
    cache_write = int(target.get("cache_write", 0)) + int(addition.get("cache_write", 0))
    output_tokens = int(target.get("output", 0)) + int(addition.get("output", 0))
    reasoning_tokens = int(target.get("reasoning", 0)) + int(addition.get("reasoning", 0))
    total_tokens = int(target.get("total", 0)) + int(addition.get("total", 0))
    if input_tokens or output_tokens:
        total_tokens = max(0, input_tokens - cached_tokens) + output_tokens
    result = {
        "input": input_tokens,
        "cached": cached_tokens,
        "output": output_tokens,
        "reasoning": reasoning_tokens,
        "total": total_tokens,
        "source": merged_source,
    }
    if cache_write > 0:
        result["cache_write"] = cache_write
    target_model = _clean_model_name(target.get("model"))
    add_model = _clean_model_name(addition.get("model"))
    if target_model and (add_model is None or add_model == target_model):
        result["model"] = target_model
    elif add_model and target_model is None:
        result["model"] = add_model
    return result


def diff_provider_usage(
    current: Dict[str, Any],
    baseline: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Compute ``current - baseline`` for cumulative thread usage counters.

    Returns ``None`` if any counter decreased (indicating a thread reset) or if
    the resulting delta is all zeros.
    """
    if baseline is None:
        return dict(current)
    for key in ("input", "cached", "cache_write", "output", "reasoning", "total"):
        if int(current.get(key, 0)) < int(baseline.get(key, 0)):
            return None
    input_tokens = int(current.get("input", 0)) - int(baseline.get("input", 0))
    cached_tokens = int(current.get("cached", 0)) - int(baseline.get("cached", 0))
    cache_write = int(current.get("cache_write", 0)) - int(baseline.get("cache_write", 0))
    output_tokens = int(current.get("output", 0)) - int(baseline.get("output", 0))
    reasoning_tokens = int(current.get("reasoning", 0)) - int(baseline.get("reasoning", 0))
    total_tokens = int(current.get("total", 0)) - int(baseline.get("total", 0))
    if input_tokens or output_tokens:
        total_tokens = max(0, input_tokens - cached_tokens) + output_tokens
    if not any(
        (
            input_tokens,
            cached_tokens,
            cache_write,
            output_tokens,
            reasoning_tokens,
            total_tokens,
        )
    ):
        return None
    delta: Dict[str, Any] = {
        "input": input_tokens,
        "cached": cached_tokens,
        "output": output_tokens,
        "reasoning": reasoning_tokens,
        "total": total_tokens,
        "source": str(current.get("source") or baseline.get("source") or "unknown"),
    }
    if cache_write > 0:
        delta["cache_write"] = cache_write
    model = _clean_model_name(current.get("model") or baseline.get("model"))
    if model:
        delta["model"] = model
    return delta


def combine_turn_usage_breakdown(
    main_usage: Optional[Dict[str, Any]],
    children_by_thread: Optional[Dict[str, Dict[str, Any]]] = None,
    *,
    by_model: Optional[Dict[str, Dict[str, Any]]] = None,
    source: str,
    model: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Build a turn's ``usage`` payload preserving main-agent and child-agent usage.

    Top-level ``input``/``cached``/``output``/``reasoning``/``total`` reflect
    the main thread's usage (or the child sum when no main-thread usage was
    reported) so callers that inspect ``payload["usage"]["input"]`` on the main
    turn see the main thread's own counter, while ``children`` carries the
    child-thread total and ``by_thread`` breakdown and ``by_model`` carries the
    per-model breakdown.
    """
    clean_children: Dict[str, Dict[str, Any]] = {}
    children_total: Optional[Dict[str, Any]] = None
    if children_by_thread:
        for thread_id, child_usage in children_by_thread.items():
            if not isinstance(thread_id, str) or not thread_id or not isinstance(child_usage, dict):
                continue
            if not any(int(child_usage.get(k, 0)) > 0 for k in _USAGE_COUNT_KEYS):
                continue
            clean_children[thread_id] = dict(child_usage)
            children_total = accumulate_provider_usage(children_total, child_usage, source=source)

    base = (
        dict(main_usage)
        if main_usage is not None
        else (dict(children_total) if children_total is not None else None)
    )
    if base is None:
        return None
    base["source"] = source
    effective_model = _clean_model_name(model) or _clean_model_name(base.get("model"))
    if effective_model:
        base["model"] = effective_model
    if main_usage is not None and clean_children:
        base["main"] = dict(main_usage)
    if clean_children and children_total is not None:
        base["children"] = {
            **children_total,
            "by_thread": clean_children,
        }
    if by_model:
        clean_models = {
            m: dict(u)
            for m, u in by_model.items()
            if isinstance(m, str)
            and m
            and isinstance(u, dict)
            and any(int(u.get(k, 0)) > 0 for k in _USAGE_COUNT_KEYS)
        }
        if clean_models:
            base["by_model"] = clean_models
    return base


class AgentStreamEventType(str, enum.Enum):
    """The normalized event types rendered by the structured pane."""

    TURN_STARTED = "turn_started"
    TURN_COMPLETED = "turn_completed"
    TEXT_DELTA = "text_delta"
    THINKING_DELTA = "thinking_delta"
    TOOL_CALL_STARTED = "tool_call_started"
    TOOL_CALL_COMPLETED = "tool_call_completed"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_RESOLVED = "approval_resolved"
    ERROR = "error"
    STATUS = "status"


class AgentStreamEvent(BaseModel):
    """One normalized structured-stream event with a session-local cursor.

    ``turn_id`` is the stable identifier for a user turn (generated by the
    frontend as ``client_turn_id`` and echoed back by the tailer). Every event
    belonging to that turn — the user message, assistant text deltas, thinking,
    tool calls, and the terminal ``turn_completed`` — carries the same
    ``turn_id``. This lets the frontend upsert by identity rather than by text
    matching, so two identical user messages remain two distinct turns.

    ``message_id`` identifies a single message within a turn. The user message
    is ``{turn_id}:user``; assistant output is ``{turn_id}:assistant`` (or a
    provider-supplied id when available); thinking is ``{turn_id}:thinking``.
    """

    stream_sequence: int
    session_id: str
    tab_id: str
    agent_type: AgentType
    type: AgentStreamEventType
    run_epoch: Optional[int] = None
    turn_id: Optional[str] = None
    message_id: Optional[str] = None
    call_id: Optional[str] = None
    payload: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    redacted: bool = False


class AgentStreamHistoryDetail(BaseModel):
    """A turn's complete raw range available through the lazy history reader."""

    turn_id: str
    first_sequence: int
    last_sequence: int
    event_count: int


class AgentStreamEventPage(BaseModel):
    """A page of events; ``since_sequence`` is exclusive on reads.

    A backward page (``view=conversation`` opened from the tail) fills the same
    fields with the opposite direction: ``events`` are still ascending,
    ``next_sequence`` is the stream tail a live client resumes from, ``has_more``
    /``has_older`` report whether an older page exists, and ``previous_sequence``
    is the exclusive ``before_sequence`` cursor for that older page.
    """

    events: List[AgentStreamEvent]
    next_sequence: int
    has_more: bool
    has_older: bool = False
    previous_sequence: int = -1
    history_details: List[AgentStreamHistoryDetail] = Field(default_factory=list)
    attributed_tool_ids: List[str] = Field(default_factory=list)
