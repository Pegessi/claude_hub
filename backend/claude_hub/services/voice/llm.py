"""Minimal streaming LLM client for the voice companion.

Credentials resolve in order: explicit companion user preference (per-Chat or
global default), explicit ``CLAUDE_HUB_VOICE_LLM_*`` settings, a named env
preset, the Chat tab's Claude launch env, then the backend process env.
Secrets are never logged or returned to clients.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional
from urllib.parse import urlparse

import httpx

from ..proxy_rules import create_async_client
from .config import VoiceSettings
from .preferences import CompanionLLMSelection, VoicePreferencesStore, normalize_model_name

logger = logging.getLogger(__name__)

SUPER_RELAY_HOST = (
    os.environ.get("CLAUDE_HUB_VOICE_FAST_RELAY_HOST", "relay.example.invalid").strip().casefold()
)
SUPER_RELAY_FAST_MODEL = os.environ.get(
    "CLAUDE_HUB_VOICE_FAST_RELAY_MODEL", "model_api/fast-reasoning"
).strip()

_TAB_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_OPENAI_REASONING_MODEL_RE = re.compile(
    r"(?:seed|deepseek|reason|thinking|qwq|gpt-?5|(?:^|[/_-])(?:o[134]|r1)(?:$|[/_-]))",
    re.IGNORECASE,
)


class VoiceLLMError(RuntimeError):
    pass


@dataclass(frozen=True)
class LLMEndpoint:
    protocol: str
    base_url: str
    api_key: str
    model: str
    source: str
    bearer: bool = False


def _extract_host(base_url: str) -> str:
    raw = (base_url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    return (parsed.hostname or "").casefold()


def _default_model_for_gateway(protocol: str, base_url: str) -> Optional[str]:
    host = _extract_host(base_url)
    lower_url = (base_url or "").casefold()
    if SUPER_RELAY_HOST in host or SUPER_RELAY_HOST in lower_url:
        return SUPER_RELAY_FAST_MODEL
    if "deepseek.com" in host or "deepseek.com" in lower_url:
        return "deepseek-chat"
    if protocol == "anthropic" and (not host or "anthropic.com" in host):
        return "claude-haiku-4-5"
    if protocol == "openai" and (not host or "openai.com" in host):
        return "gpt-4o-mini"
    return None


def _tab_launch_env(runtime_home: Path, tab_id: str) -> Dict[str, str]:
    if not _TAB_ID.fullmatch(tab_id):
        return {}
    path = runtime_home / "launch_env" / f"{tab_id}.settings.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    env = payload.get("env") if isinstance(payload, dict) else None
    if not isinstance(env, dict):
        return {}
    return {k: v for k, v in env.items() if isinstance(k, str) and isinstance(v, str)}


def _anthropic_from_env(
    env: Mapping[str, str],
    model: Optional[str],
    source: str,
    *,
    allow_gateway_default: bool = False,
) -> Optional[LLMEndpoint]:
    base = (env.get("ANTHROPIC_BASE_URL") or "").strip()
    api_key = (env.get("ANTHROPIC_API_KEY") or "").strip()
    token = (env.get("ANTHROPIC_AUTH_TOKEN") or "").strip()
    if not (api_key or token):
        return None
    chosen = (
        model
        or (env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL") or "").strip()
        or (env.get("ANTHROPIC_MODEL") or "").strip()
        or ((env.get("OPENAI_MODEL") or "").strip() if allow_gateway_default else "")
    )
    if not chosen and allow_gateway_default:
        chosen = _default_model_for_gateway("anthropic", base) or ""
    if not chosen:
        return None
    return LLMEndpoint(
        "anthropic",
        base or "https://api.anthropic.com",
        api_key or token,
        chosen,
        source,
        bearer=not api_key,
    )


def _openai_from_env(
    env: Mapping[str, str],
    model: Optional[str],
    source: str,
    *,
    allow_gateway_default: bool = False,
) -> Optional[LLMEndpoint]:
    api_key = (env.get("OPENAI_API_KEY") or "").strip()
    if not api_key:
        return None
    base = (env.get("OPENAI_BASE_URL") or "").strip()
    chosen = (
        model
        or (env.get("OPENAI_MODEL") or "").strip()
        or (env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL") or "").strip()
        or (env.get("ANTHROPIC_MODEL") or "").strip()
    )
    if not chosen and allow_gateway_default:
        chosen = _default_model_for_gateway("openai", base) or ""
    if not chosen:
        return None
    return LLMEndpoint(
        "openai",
        base or "https://api.openai.com/v1",
        api_key,
        chosen,
        source,
        bearer=True,
    )


def _endpoint_from_env(
    env: Mapping[str, str],
    model: Optional[str],
    source: str,
    *,
    allow_gateway_default: bool = False,
) -> Optional[LLMEndpoint]:
    anthropic_ep = _anthropic_from_env(
        env, model, source, allow_gateway_default=allow_gateway_default
    )
    if anthropic_ep is not None:
        return anthropic_ep
    return _openai_from_env(env, model, source, allow_gateway_default=allow_gateway_default)


def _resolve_active_selection(
    settings: VoiceSettings,
    runtime_home: Path,
    tab_id: str,
    active: CompanionLLMSelection,
) -> LLMEndpoint:
    try:
        model_override = normalize_model_name(active.model)
    except ValueError as exc:
        raise VoiceLLMError(str(exc)) from None

    if active.source == "preset":
        from ..env_preset_resolver import resolve_env_preset

        preset_ref = (active.preset or "").strip()
        if not preset_ref:
            raise VoiceLLMError("Companion preset name or ID is required")
        try:
            resolved_id, preset_env = resolve_env_preset(preset_ref)
        except ValueError as exc:
            raise VoiceLLMError(f"Voice LLM env preset is unusable: {exc}") from None
        endpoint = _endpoint_from_env(
            preset_env,
            model_override,
            f"preset:{resolved_id}",
            allow_gateway_default=True,
        )
        if endpoint is None:
            raise VoiceLLMError(
                f"Env preset '{resolved_id}' has no usable LLM credentials or model"
            )
        return endpoint

    if active.source == "tab":
        tab_env = _tab_launch_env(runtime_home, tab_id)
        endpoint = _endpoint_from_env(
            tab_env,
            model_override,
            "Chat launch env",
            allow_gateway_default=True,
        )
        if endpoint is None:
            raise VoiceLLMError("This Chat has no usable LLM credentials for the voice companion")
        return endpoint

    if active.source == "settings":
        if settings.llm_base_url:
            chosen_model = model_override or settings.llm_model
            if not chosen_model:
                raise VoiceLLMError("CLAUDE_HUB_VOICE_LLM_MODEL is required with LLM_BASE_URL")
            key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else ""
            return LLMEndpoint(
                settings.llm_protocol, settings.llm_base_url, key, chosen_model, "voice settings"
            )
        if settings.llm_env_preset:
            from ..env_preset_resolver import resolve_env_preset

            try:
                _, preset_env = resolve_env_preset(settings.llm_env_preset)
            except ValueError as exc:
                raise VoiceLLMError(f"Voice LLM env preset is unusable: {exc}") from None
            endpoint = _endpoint_from_env(
                preset_env,
                model_override or settings.llm_model,
                "env preset",
                allow_gateway_default=True,
            )
            if endpoint is not None:
                return endpoint
        raise VoiceLLMError("Server voice LLM settings are not configured")

    raise VoiceLLMError(f"Unsupported companion LLM source: {active.source!r}")


def resolve_endpoint(
    settings: VoiceSettings,
    runtime_home: Path,
    tab_id: str,
    selection: Optional[CompanionLLMSelection] = None,
) -> LLMEndpoint:
    active: Optional[CompanionLLMSelection]
    if selection is not None:
        active = None if selection.source == "default" else selection
    else:
        active = VoicePreferencesStore(runtime_home).load().effective_selection(tab_id)

    if active is not None:
        return _resolve_active_selection(settings, runtime_home, tab_id, active)

    if settings.llm_base_url:
        if not settings.llm_model:
            raise VoiceLLMError("CLAUDE_HUB_VOICE_LLM_MODEL is required with LLM_BASE_URL")
        key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else ""
        return LLMEndpoint(
            settings.llm_protocol, settings.llm_base_url, key, settings.llm_model, "voice settings"
        )
    candidates: List[tuple[str, Mapping[str, str]]] = []
    if settings.llm_env_preset:
        from ..env_preset_resolver import resolve_env_preset

        try:
            preset_env = resolve_env_preset(settings.llm_env_preset)[1]
        except ValueError as exc:
            raise VoiceLLMError(f"Voice LLM env preset is unusable: {exc}") from None
        preset_ep = _endpoint_from_env(
            preset_env, settings.llm_model, "env preset", allow_gateway_default=True
        )
        if preset_ep is not None:
            return preset_ep
        candidates.append(("env preset", preset_env))
    candidates.append(("Chat launch env", _tab_launch_env(runtime_home, tab_id)))
    candidates.append(("backend env", os.environ))
    for source, env in candidates:
        endpoint = _anthropic_from_env(env, settings.llm_model, source)
        if endpoint is not None:
            return endpoint
    raise VoiceLLMError(
        "No LLM credentials for the voice companion. Set CLAUDE_HUB_VOICE_LLM_ENV_PRESET "
        "or CLAUDE_HUB_VOICE_LLM_BASE_URL/MODEL/API_KEY."
    )


def _suggested_models(
    env: Mapping[str, str], protocol: str, base_url: str, default_model: str
) -> List[Dict[str, str]]:
    host = _extract_host(base_url)
    lower_url = (base_url or "").casefold()
    seen: set[str] = set()
    items: List[Dict[str, str]] = []

    def add(raw_id: Optional[str], label: Optional[str] = None) -> None:
        try:
            norm = normalize_model_name(raw_id)
        except ValueError:
            return
        if not norm or norm in seen:
            return
        seen.add(norm)
        items.append({"id": norm, "label": label or norm})

    if SUPER_RELAY_HOST and (SUPER_RELAY_HOST in host or SUPER_RELAY_HOST in lower_url):
        short_fast = SUPER_RELAY_FAST_MODEL.rsplit("/", 1)[-1]
        add(SUPER_RELAY_FAST_MODEL, f"{short_fast} (Fast · ~280ms)")
        add("openai/qwen3.8-27b", "openai/qwen3.8-27b")
    elif "deepseek.com" in host or "deepseek.com" in lower_url:
        add("deepseek-flash", "deepseek-flash (Fast)")
        add("deepseek-chat", "deepseek-chat")
    elif "anthropic.com" in host or "claude" in host or (protocol == "anthropic" and not host):
        add("claude-haiku-4-5", "claude-haiku-4-5 (Fast)")

    add(env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL"))
    add(env.get("ANTHROPIC_MODEL"))
    add(env.get("OPENAI_MODEL"))
    add(default_model)
    return items


def list_companion_providers(
    settings: VoiceSettings, runtime_home: Path, tab_id: str = ""
) -> List[Dict[str, Any]]:
    """Inspect usable companion LLM sources without ever returning secrets."""
    from .. import env_preset_resolver as preset_resolver
    from ..env_preset_resolver import (
        BUILT_IN_PRESET_NAMES,
        EnvPresetParseError,
        _builtin_env,
        parse_env_text,
    )
    from ..env_presets import BUILT_IN_PRESET_IDS

    providers: List[Dict[str, Any]] = []

    if settings.llm_base_url and settings.llm_model:
        providers.append(
            {
                "id": "settings",
                "source": "settings",
                "preset": None,
                "label": "Voice Settings",
                "protocol": settings.llm_protocol,
                "base_host": _extract_host(settings.llm_base_url),
                "default_model": settings.llm_model,
                "suggested_models": _suggested_models(
                    {}, settings.llm_protocol, settings.llm_base_url, settings.llm_model
                ),
            }
        )

    if tab_id:
        tab_env = _tab_launch_env(runtime_home, tab_id)
        tab_ep = _endpoint_from_env(tab_env, None, "Chat launch env", allow_gateway_default=True)
        if tab_ep is not None:
            providers.append(
                {
                    "id": "tab",
                    "source": "tab",
                    "preset": None,
                    "label": "This Chat",
                    "protocol": tab_ep.protocol,
                    "base_host": _extract_host(tab_ep.base_url),
                    "default_model": tab_ep.model,
                    "suggested_models": _suggested_models(
                        tab_env, tab_ep.protocol, tab_ep.base_url, tab_ep.model
                    ),
                }
            )

    preset_state = preset_resolver.env_preset_manager.list_presets()
    hidden_builtins = {
        str(item)
        for item in (preset_state.get("hidden_builtin_ids") or [])
        if isinstance(item, str)
    }

    for preset_id, display_name in BUILT_IN_PRESET_NAMES.items():
        if preset_id in hidden_builtins or preset_id not in BUILT_IN_PRESET_IDS:
            continue
        try:
            builtin_env = _builtin_env(preset_id)
        except EnvPresetParseError:
            continue
        builtin_ep = _endpoint_from_env(
            builtin_env, None, f"preset:{preset_id}", allow_gateway_default=True
        )
        if builtin_ep is not None:
            providers.append(
                {
                    "id": f"preset:{preset_id}",
                    "source": "preset",
                    "preset": preset_id,
                    "label": display_name,
                    "protocol": builtin_ep.protocol,
                    "base_host": _extract_host(builtin_ep.base_url),
                    "default_model": builtin_ep.model,
                    "suggested_models": _suggested_models(
                        builtin_env, builtin_ep.protocol, builtin_ep.base_url, builtin_ep.model
                    ),
                }
            )

    for item in preset_state.get("custom_presets") or []:
        if not isinstance(item, dict):
            continue
        preset_id = str(item.get("id") or "").strip()
        preset_name = str(item.get("name") or preset_id).strip() or preset_id
        preset_text = str(item.get("text") or "")
        if not preset_id or not preset_text:
            continue
        try:
            custom_env = parse_env_text(preset_text)
        except EnvPresetParseError:
            continue
        custom_ep = _endpoint_from_env(
            custom_env, None, f"preset:{preset_id}", allow_gateway_default=True
        )
        if custom_ep is not None:
            providers.append(
                {
                    "id": f"preset:{preset_id}",
                    "source": "preset",
                    "preset": preset_id,
                    "label": preset_name,
                    "protocol": custom_ep.protocol,
                    "base_host": _extract_host(custom_ep.base_url),
                    "default_model": custom_ep.model,
                    "suggested_models": _suggested_models(
                        custom_env, custom_ep.protocol, custom_ep.base_url, custom_ep.model
                    ),
                }
            )

    return providers


def _openai_supports_reasoning_effort(model: str) -> bool:
    return bool(_OPENAI_REASONING_MODEL_RE.search(model or ""))


def _should_retry_without_param(status_code: int, detail: str, param: str) -> bool:
    if status_code != 400:
        return False
    lowered = detail.casefold()
    if param.casefold() in lowered:
        return True
    return any(
        marker in lowered
        for marker in (
            "unknown parameter",
            "unknown field",
            "unrecognized",
            "extra inputs",
            "extra_forbidden",
            "additional properties",
            "unexpected field",
            "unsupported parameter",
        )
    )


async def _sse_data(response: httpx.Response) -> AsyncIterator[dict]:
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            item = json.loads(data)
        except json.JSONDecodeError:
            raise VoiceLLMError("Voice LLM returned malformed stream data") from None
        if isinstance(item, dict):
            yield item


async def stream_reply(
    endpoint: LLMEndpoint,
    system: str,
    messages: List[Dict[str, str]],
    *,
    max_tokens: int,
    timeout: float,
    client: Optional[httpx.AsyncClient] = None,
    prompt_cache: bool = False,
    disable_thinking: bool = True,
    interactive: bool = True,
) -> AsyncIterator[str]:
    """Yield reply text deltas."""
    base = endpoint.base_url.rstrip("/")
    removable_params: tuple[str, ...] = ()
    if endpoint.protocol == "openai":
        url = f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        headers = {"content-type": "application/json"}
        if endpoint.api_key:
            headers["authorization"] = f"Bearer {endpoint.api_key}"
        body: dict[str, Any] = {
            "model": endpoint.model,
            "max_tokens": max_tokens,
            "stream": True,
            "messages": [{"role": "system", "content": system}, *messages],
        }
        if disable_thinking and _openai_supports_reasoning_effort(endpoint.model):
            body["reasoning_effort"] = "none"
            removable_params = ("reasoning_effort",)
    else:
        url = f"{base}/v1/messages"
        headers = {"content-type": "application/json", "anthropic-version": "2023-06-01"}
        if endpoint.bearer:
            headers["authorization"] = f"Bearer {endpoint.api_key}"
        else:
            headers["x-api-key"] = endpoint.api_key
        body = {
            "model": endpoint.model,
            "max_tokens": max_tokens,
            "stream": True,
            "system": system,
            "messages": messages,
        }
        if disable_thinking:
            body["thinking"] = {"type": "disabled"}
            if _openai_supports_reasoning_effort(endpoint.model):
                body["reasoning_effort"] = "none"
                removable_params = ("thinking", "reasoning_effort")
            else:
                removable_params = ("thinking",)
        # Explicit opt-in: compatible gateways may not support this API feature.
        # Automatic caching advances its breakpoint with the growing conversation.
        if prompt_cache:
            body["cache_control"] = {"type": "ephemeral"}

    owned = client is None
    http = client or create_async_client(
        endpoint.base_url, timeout=httpx.Timeout(timeout, connect=10.0)
    )
    prompt_chars = len(system) + sum(len(str(item.get("content") or "")) for item in messages)
    fast_non_thinking = (
        interactive
        and disable_thinking
        and timeout >= 5.0
        and max_tokens < 1024
        and prompt_chars < 12000
    )
    read_schedule = (2.0, 3.0, 5.0, 8.0) if fast_non_thinking else (timeout, timeout)
    max_attempts = len(read_schedule)
    try:
        request_body = body
        active_params = removable_params
        force_fresh_conn = False
        for attempt_index in range(max_attempts):
            req_headers = {**headers, "connection": "close"} if force_fresh_conn else headers
            read_timeout = min(timeout, read_schedule[attempt_index])
            req_timeout = httpx.Timeout(
                timeout,
                connect=min(4.0 if fast_non_thinking else 10.0, timeout),
                read=read_timeout,
            )
            emitted = False
            try:
                async with http.stream(
                    "POST",
                    url,
                    headers=req_headers,
                    json=request_body,
                    timeout=req_timeout,
                ) as response:
                    if response.status_code >= 400:
                        detail = (await response.aread()).decode("utf-8", "replace")[:300]
                        if (
                            active_params
                            and any(
                                _should_retry_without_param(response.status_code, detail, p)
                                for p in active_params
                            )
                            and attempt_index + 1 < max_attempts
                        ):
                            lowered = detail.casefold()
                            if (
                                "reasoning_effort" in active_params
                                and "reasoning_effort" in lowered
                                and "thinking" not in lowered
                            ):
                                drop = {"reasoning_effort"}
                            else:
                                drop = set(active_params)
                            request_body = {k: v for k, v in request_body.items() if k not in drop}
                            active_params = tuple(p for p in active_params if p not in drop)
                            continue
                        if (
                            fast_non_thinking
                            and response.status_code in (429, 502, 503, 504)
                            and attempt_index + 1 < max_attempts
                        ):
                            force_fresh_conn = True
                            await asyncio.sleep(0.25 * (attempt_index + 1))
                            continue
                        raise VoiceLLMError(
                            f"Voice LLM returned HTTP {response.status_code}: {detail}"
                        )
                    finished = False
                    stop_reason: Optional[str] = None
                    async for item in _sse_data(response):
                        if endpoint.protocol == "openai":
                            if item.get("error"):
                                raise VoiceLLMError("Voice LLM stream returned an error")
                            for choice in item.get("choices") or []:
                                reason = choice.get("finish_reason")
                                if reason is not None:
                                    if reason != "stop":
                                        raise VoiceLLMError(
                                            f"Voice LLM reply was incomplete ({reason})"
                                        )
                                    finished = True
                                text = (choice.get("delta") or {}).get("content")
                                if isinstance(text, str) and text:
                                    emitted = True
                                    yield text
                        elif item.get("type") == "content_block_delta":
                            delta = item.get("delta") or {}
                            if delta.get("type") == "text_delta" and delta.get("text"):
                                emitted = True
                                yield str(delta["text"])
                        elif item.get("type") == "error":
                            raise VoiceLLMError("Voice LLM stream returned an error")
                        elif item.get("type") == "message_delta":
                            stop_reason = (item.get("delta") or {}).get("stop_reason")
                            if stop_reason and stop_reason not in ("end_turn", "stop_sequence"):
                                raise VoiceLLMError(
                                    f"Voice LLM reply was incomplete ({stop_reason})"
                                )
                        elif item.get("type") == "message_stop":
                            finished = stop_reason in ("end_turn", "stop_sequence")
                    if not finished:
                        raise VoiceLLMError("Voice LLM stream ended without a complete reply")
                    break
            except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                if fast_non_thinking and not emitted and attempt_index + 1 < max_attempts:
                    logger.warning(
                        "Voice LLM stalled before first token (%s on attempt %d); retrying fresh connection",
                        type(exc).__name__,
                        attempt_index + 1,
                    )
                    force_fresh_conn = True
                    continue
                raise VoiceLLMError(f"Voice LLM request failed: {type(exc).__name__}") from None
    except httpx.HTTPError as exc:
        raise VoiceLLMError(f"Voice LLM request failed: {type(exc).__name__}") from None
    finally:
        if owned:
            await http.aclose()
