"""Pure model-catalog transformations; probing and caching stay in native."""

from __future__ import annotations

import re
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ....models import StreamModelOption, StreamReasoningEffortOption


def apply_provider_fast_env(
    agent_type: Any,
    env: Dict[str, str],
    *,
    model: Optional[str] = None,
    fast: Optional[bool] = None,
) -> None:
    """Apply or clear the provider's fast-mode env key when supported."""
    if fast is None:
        return
    from .spec import get_spec

    spec = get_spec(agent_type)
    fast_key = spec.fast_env_key
    if not fast_key:
        return
    if not fast:
        env.pop(fast_key, None)
        return
    if getattr(agent_type, "value", str(agent_type)) == "claude":
        if claude_model_supports_fast(model, env):
            env[fast_key] = "1"
        else:
            env.pop(fast_key, None)
    else:
        env[fast_key] = "1"


def claude_model_supports_fast(
    model_id: Optional[str], env: Optional[Mapping[str, str]] = None
) -> bool:
    """Return whether Claude Code 2.1+ advertises Fast mode for ``model_id``.

    Claude Code enables Fast mode only on first-party Opus 4.8 / Opus 5+
    models (``opus``, ``claude-opus-4-8``, ``claude-opus-5*``). Custom
    third-party ``ANTHROPIC_BASE_URL`` gateways and non-Opus models (Sonnet,
    Haiku, Fable) do not support Fast mode.
    """
    if env:
        base_url = (
            (env.get("ANTHROPIC_BASE_URL") or env.get("anthropic_base_url") or "").strip().lower()
        )
        if base_url and "anthropic.com" not in base_url:
            return False
    cleaned = (model_id or "").strip().lower()
    if not cleaned or cleaned in {"default", "opus"}:
        return True
    return "opus-4-8" in cleaned or "opus-4.8" in cleaned or "opus-5" in cleaned


def _codex_row_supports_fast(item: Mapping[str, Any]) -> bool:
    """Return whether a Codex ``model/list`` or cache row advertises Fast speed tier."""
    if item.get("supportsFast") is True or item.get("supports_fast") is True:
        return True
    speed_tiers = item.get("additionalSpeedTiers")
    if isinstance(speed_tiers, list) and any(
        isinstance(tier, str) and tier.strip().lower() in {"fast", "priority"}
        for tier in speed_tiers
    ):
        return True
    service_tiers = item.get("serviceTiers")
    if isinstance(service_tiers, list):
        for tier in service_tiers:
            if isinstance(tier, dict):
                tier_id = str(tier.get("id") or "").strip().lower()
                tier_name = str(tier.get("name") or "").strip().lower()
                if tier_id in {"fast", "priority"} or tier_name == "fast":
                    return True
            elif isinstance(tier, str) and tier.strip().lower() in {"fast", "priority"}:
                return True
    return False


def model_options_from_ids(model_ids: Sequence[str]) -> List[StreamModelOption]:
    """Build fresh model options without retaining a catalog or cache."""
    return [
        StreamModelOption(id=model_id, label=model_id, description="") for model_id in model_ids
    ]


def codex_cache_rows(payload: Any) -> List[Dict[str, Any]]:
    """Translate the CLI cache schema into the app-server model/list schema."""
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        return []
    rows = []
    for item in payload["models"]:
        if not isinstance(item, dict):
            continue
        raw_efforts = item.get("supported_reasoning_levels")
        rows.append(
            {
                "model": item.get("slug"),
                "displayName": item.get("display_name"),
                "description": item.get("description"),
                "hidden": item.get("visibility") != "list" or item.get("supported_in_api") is False,
                "defaultReasoningEffort": item.get("default_reasoning_level"),
                "serviceTiers": item.get("service_tiers"),
                "additionalSpeedTiers": item.get("additional_speed_tiers"),
                "supportedReasoningEfforts": [
                    {
                        "reasoningEffort": effort.get("effort"),
                        "description": effort.get("description"),
                    }
                    for effort in (raw_efforts if isinstance(raw_efforts, list) else [])
                    if isinstance(effort, dict)
                ],
            }
        )
    return rows


def parse_codex_models(
    data: Sequence[Any],
    *,
    reasoning_efforts: AbstractSet[str],
    reasoning_labels: Mapping[str, str],
) -> List[StreamModelOption]:
    """Parse highest-priority rows first, including hidden-row exclusions."""
    options: List[StreamModelOption] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        model = item.get("model")
        if not isinstance(model, str) or not model.strip() or model in seen:
            continue
        seen.add(model)
        if item.get("hidden") is True:
            continue
        efforts: List[StreamReasoningEffortOption] = []
        seen_efforts: set[str] = set()
        raw_efforts = item.get("supportedReasoningEfforts")
        for raw in raw_efforts if isinstance(raw_efforts, list) else []:
            if not isinstance(raw, dict):
                continue
            effort = raw.get("reasoningEffort")
            if (
                not isinstance(effort, str)
                or effort not in reasoning_efforts
                or effort in seen_efforts
            ):
                continue
            seen_efforts.add(effort)
            description = raw.get("description")
            efforts.append(
                StreamReasoningEffortOption(
                    id=effort,
                    label=reasoning_labels[effort],
                    description=description if isinstance(description, str) else "",
                )
            )
        default_effort = item.get("defaultReasoningEffort")
        if not isinstance(default_effort, str) or default_effort not in seen_efforts:
            default_effort = None
        label = item.get("displayName")
        description = item.get("description")
        options.append(
            StreamModelOption(
                id=model,
                label=label if isinstance(label, str) and label else model,
                description=description if isinstance(description, str) else "",
                provider_model_id=model,
                supports_fast=_codex_row_supports_fast(item),
                default_reasoning_effort=default_effort,
                supported_reasoning_efforts=efforts,
            )
        )
    return options


def claude_env_options(
    env: Mapping[str, str], *, model_env_keys: Sequence[str]
) -> List[StreamModelOption]:
    """Build the Claude catalog advertised by one tab's launch env."""
    model_ids: List[str] = []
    seen: set[str] = set()
    for key in model_env_keys:
        model_id = env.get(key, "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        model_ids.append(model_id)
    return [
        StreamModelOption(
            id=model_id,
            label=model_id,
            description="",
            supports_fast=claude_model_supports_fast(model_id, env),
        )
        for model_id in model_ids
    ]


def parse_list_models(
    raw: str, *, osc_re: re.Pattern[str], ansi_re: re.Pattern[str], marker_re: re.Pattern[str]
) -> List[StreamModelOption]:
    """Parse ``agent --list-models`` output into model options.

    Each non-empty line is ``<id>  - <label>`` with optional ANSI colors and
    trailing ``(default)``/``(current)`` markers. Malformed lines are skipped;
    ids are deduped. An empty result signals the caller to fall back.
    """
    options: List[StreamModelOption] = []
    seen: set[str] = set()
    for line in raw.splitlines():
        line = osc_re.sub("", line)
        line = ansi_re.sub("", line).strip()
        if not line or " - " not in line:
            continue
        model_id, label = line.split(" - ", 1)
        model_id = model_id.strip()
        label = marker_re.sub("", label.replace("\u200b", "").replace("\ufeff", "").strip()).strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        options.append(StreamModelOption(id=model_id, label=label or model_id, description=""))
    return options


_ANTIGRAVITY_MODEL_ID_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)+$")


def parse_antigravity_models(
    raw: str, *, osc_re: re.Pattern[str], ansi_re: re.Pattern[str], marker_re: re.Pattern[str]
) -> List[StreamModelOption]:
    """Parse ``agyx models`` output into model options.

    Each non-empty catalog row is ``<id>\\t<label>`` (when piped) or
    ``<id>  <label>`` (two or more spaces in TTY mode), with optional ANSI
    sequences or carriage-return spinner frames. Malformed lines are skipped;
    ids are deduped. An empty result signals the caller to fall back.
    """
    options: List[StreamModelOption] = []
    seen: set[str] = set()
    for raw_line in raw.split("\n"):
        cleaned = ansi_re.sub("", osc_re.sub("", raw_line))
        segments = [seg.strip() for seg in cleaned.split("\r") if seg.strip()]
        if not segments:
            continue
        line = segments[-1]
        if "\t" in line:
            model_id, label = line.split("\t", 1)
        else:
            parts = re.split(r"\s{2,}", line, maxsplit=1)
            if len(parts) != 2:
                continue
            model_id, label = parts
        model_id = model_id.strip()
        label = marker_re.sub("", label.strip()).strip()
        if not model_id or not _ANTIGRAVITY_MODEL_ID_RE.fullmatch(model_id) or model_id in seen:
            continue
        seen.add(model_id)
        options.append(StreamModelOption(id=model_id, label=label or model_id, description=""))
    return options


def _clean_cursor_group_label(raw_label: str, *, strip_fast: bool) -> str:
    label = raw_label.replace("\u200b", "").replace("\ufeff", "").strip()
    if strip_fast:
        label = re.sub(r"\s+Fast$", "", label, flags=re.IGNORECASE).strip()
    effort_labels = "|".join(
        re.escape(item)
        for item in ("Extra High", "Minimal", "Medium", "High", "None", "Low", "Max")
    )
    label = re.sub(
        rf"\s+(?:{effort_labels})(?=\s+Thinking$|\s+Fast$|$)",
        "",
        label,
        flags=re.IGNORECASE,
    )
    if strip_fast:
        label = re.sub(r"\s+Fast$", "", label, flags=re.IGNORECASE).strip()
    return re.sub(r"\s{2,}", " ", label).strip()


def group_cursor_model_options(
    options: Sequence[StreamModelOption],
    *,
    reasoning_efforts: AbstractSet[str],
    reasoning_labels: Mapping[str, str],
) -> List[StreamModelOption]:
    """Collapse Cursor's parameterized model ids and ``-fast`` pairs into unified model options.

    Cursor exposes effort and ``-fast`` as suffixes on the provider model id
    (for example ``grok-4.7-high`` / ``grok-4.7-high-fast`` or ``composer-2.5``
    / ``composer-2.5-fast``). Capabilities normalize both into a single base
    model option with ``supports_fast=True``, ``fast_provider_model_id``, and
    per-effort ``provider_model_id`` / ``fast_provider_model_id``.
    """

    grouped: Dict[str, StreamModelOption] = {}
    fast_default_effort: Dict[str, Optional[str]] = {}
    ordered: List[StreamModelOption] = []
    effort_suffixes = sorted(reasoning_efforts, key=len, reverse=True)
    candidates: List[Tuple[StreamModelOption, str, bool, Optional[str]]] = []
    evidence: Dict[Tuple[str, bool], set[str]] = {}
    has_non_fast_by_stem: Dict[str, bool] = {}
    provider_ids = {option.id for option in options}
    for option in options:
        provider_id = option.id
        fast = provider_id.endswith("-fast")
        stem = provider_id[:-5] if fast else provider_id
        effort: Optional[str] = None
        # Older Cursor catalogs spell xhigh as ``extra-high`` in some ids.
        if stem.endswith("-extra-high"):
            effort = "xhigh"
            stem = stem[:-11]
        else:
            for candidate in effort_suffixes:
                if stem.endswith(f"-{candidate}"):
                    effort = candidate
                    stem = stem[: -(len(candidate) + 1)]
                    break
        candidates.append((option, stem, fast, effort))
        if not fast:
            has_non_fast_by_stem[stem] = True
        if effort is not None:
            evidence.setdefault((stem, fast), set()).add(effort)

    for option, stem, fast, effort in candidates:
        provider_id = option.id
        base_id = f"{stem}-fast" if fast else stem
        variants = evidence.get((stem, False), set()) | evidence.get((stem, True), set())
        # A suffix such as ``-medium`` may be part of a real model name. Only
        # collapse it when the catalog proves this is an effort family.
        is_family = (
            len(variants) >= 2
            or base_id in provider_ids
            or stem in provider_ids
            or f"{stem}-fast" in provider_ids
        )
        if effort is None or not is_family:
            cleaned_label = option.label.replace("\u200b", "").replace("\ufeff", "").strip()
            standalone = option.model_copy(
                update={"provider_model_id": provider_id, "label": cleaned_label or option.label}
            )
            ordered.append(standalone)
            continue

        has_non_fast = has_non_fast_by_stem.get(stem, False)
        group_id = stem if has_non_fast else f"{stem}-fast"
        group = grouped.get(stem)
        if group is None:
            label = _clean_cursor_group_label(option.label, strip_fast=has_non_fast)
            if not has_non_fast and fast and not label.lower().endswith(" fast"):
                label = f"{label} Fast"
            group = StreamModelOption(
                id=group_id,
                label=label,
                description=option.description,
                provider_model_id=provider_id,
                supports_fast=fast,
                fast_provider_model_id=provider_id if fast else None,
                default_reasoning_effort=effort,
                supported_reasoning_efforts=[],
            )
            grouped[stem] = group
            fast_default_effort[stem] = effort if fast else None
            ordered.append(group)
        elif not fast:
            # Prefer the non-fast option's cleaned label when a fast variant appeared first.
            group.label = _clean_cursor_group_label(option.label, strip_fast=True)

        if fast:
            group.supports_fast = True
            prev_fast_default = fast_default_effort.get(stem)
            if (
                group.fast_provider_model_id is None
                or effort == "medium"
                or (effort == "high" and prev_fast_default != "medium")
            ):
                group.fast_provider_model_id = provider_id
                fast_default_effort[stem] = effort
        else:
            # Prefer medium, then high, as the standard representative id used by Default.
            if (
                group.provider_model_id is None
                or str(group.provider_model_id).endswith("-fast")
                or effort == "medium"
                or (effort == "high" and group.default_reasoning_effort != "medium")
            ):
                group.default_reasoning_effort = effort
                group.provider_model_id = provider_id

        existing_effort = next(
            (item for item in group.supported_reasoning_efforts if item.id == effort),
            None,
        )
        if existing_effort is None:
            group.supported_reasoning_efforts.append(
                StreamReasoningEffortOption(
                    id=effort,
                    label=reasoning_labels[effort],
                    provider_model_id=provider_id,
                    fast_provider_model_id=provider_id if fast else None,
                )
            )
        elif fast:
            existing_effort.fast_provider_model_id = provider_id
        else:
            existing_effort.provider_model_id = provider_id

    standalone_by_id = {item.id: item for item in ordered if not item.supported_reasoning_efforts}
    consumed_standalone_ids: set[str] = set()
    for stem, group in grouped.items():
        consumed_standalone_ids.add(group.id)
        default_option = standalone_by_id.get(stem)
        if default_option is not None:
            consumed_standalone_ids.add(default_option.id)
            group.provider_model_id = default_option.provider_model_id
            group.default_reasoning_effort = "medium"
            med = next(
                (item for item in group.supported_reasoning_efforts if item.id == "medium"),
                None,
            )
            if med is None:
                group.supported_reasoning_efforts.append(
                    StreamReasoningEffortOption(
                        id="medium",
                        label=reasoning_labels["medium"],
                        provider_model_id=default_option.provider_model_id,
                    )
                )
            else:
                med.provider_model_id = default_option.provider_model_id
        fast_standalone = standalone_by_id.get(f"{stem}-fast")
        if fast_standalone is not None:
            consumed_standalone_ids.add(fast_standalone.id)
            group.supports_fast = True
            group.fast_provider_model_id = fast_standalone.provider_model_id
            med = next(
                (item for item in group.supported_reasoning_efforts if item.id == "medium"),
                None,
            )
            if med is not None and med.fast_provider_model_id is None:
                med.fast_provider_model_id = fast_standalone.provider_model_id

    # Pair standalone ``<stem>`` and ``<stem>-fast`` models (for example ``composer-2.5`` + ``composer-2.5-fast``).
    for item in ordered:
        if item.supported_reasoning_efforts or item.id in consumed_standalone_ids:
            continue
        if item.id.endswith("-fast"):
            continue
        fast_counterpart = standalone_by_id.get(f"{item.id}-fast")
        if fast_counterpart is not None and fast_counterpart.id not in consumed_standalone_ids:
            item.supports_fast = True
            item.fast_provider_model_id = fast_counterpart.provider_model_id or fast_counterpart.id
            consumed_standalone_ids.add(fast_counterpart.id)

    return [
        item
        for item in ordered
        if item.supported_reasoning_efforts or item.id not in consumed_standalone_ids
    ]
