"""Normalize MASO's HTTP events without treating its mutable context as history.

MASO's ``post_llm_response`` carries the authoritative response snapshot.
``turn_end`` ends one LLM call, not the user run. Condensation archives and
rewrites its trajectory; only transport-confirmed tree quiescence completes a Hub turn.
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ...models import AgentStreamEvent, AgentStreamEventType, AgentType, ManagedSession
from ...models.agent_stream import (
    accumulate_provider_usage,
    combine_turn_usage_breakdown,
    normalize_provider_usage,
)
from .base import AgentStreamAdapter, NormalizeContext

# Fields a provider failure frame uses for its human-readable description, most
# specific first. MASO reports ``agent_error`` as ``str(exception)``; when the
# failure came from a provider frame its exception argument is that frame's
# mapping, so the string Hub receives is a Python repr of it.
_ERROR_DESCRIPTION_KEYS = ("message", "error", "detail", "reason", "description")

# Nesting bound for the description search. Provider frames wrap the real
# failure one or two levels deep ({"error": {"message": ...}}); deeper is
# payload structure, not prose.
_ERROR_DESCRIPTION_DEPTH = 3


@dataclass
class _Message:
    index: int = 0
    content: str = ""
    reasoning: str = ""


@dataclass
class _MasoTurnUsage:
    epoch: Optional[int] = None
    turn_id: Optional[str] = None
    seen_call_keys: Set[str] = field(default_factory=set)
    main: Optional[Dict[str, Any]] = None
    children: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    by_model: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    last_model: Optional[str] = None


def _as_json(value: Any) -> Optional[str]:
    """Render upstream evidence as JSON so no Python repr can reach the user."""
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        # Unreachable for SSE frames (always json.loads output), but a raise
        # here would make the tailer drop the whole error record.
        return None


def _error_mapping(error: Any) -> Optional[Dict[str, Any]]:
    """Return ``error`` as a mapping, recovering one MASO stringified away."""
    if isinstance(error, dict):
        return error
    if isinstance(error, str):
        text = error.strip()
        if text.startswith("{") and text.endswith("}"):
            try:
                parsed = ast.literal_eval(text)
            except (SyntaxError, ValueError, TypeError):
                return None  # ordinary prose that merely looks like a frame
            if isinstance(parsed, dict):
                return parsed  # a set literal parses too, and is not a frame
    return None


def _mapping_description(mapping: Dict[str, Any], depth: int) -> str:
    for key in _ERROR_DESCRIPTION_KEYS:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict) and depth > 1:
            nested = _mapping_description(value, depth - 1)
            if nested:
                return nested
    return ""


def _describe_error(error: Any) -> Tuple[str, Optional[str]]:
    """Split MASO's ``error`` field into (description, verbatim evidence).

    The description is empty when the provider reported no prose — a failure
    frame such as ``{'sequence_number': 1, 'type': 'error'}`` carries none. Hub
    cannot invent the cause, so the caller says so instead of printing the raw
    frame as if it were the error. The evidence is kept alongside, as JSON,
    because the adapter must not decide which upstream field a reader needs.
    """
    mapping = _error_mapping(error)
    if mapping is not None:
        return _mapping_description(mapping, _ERROR_DESCRIPTION_DEPTH), _as_json(mapping)
    if isinstance(error, str):
        return error.strip(), None
    if error is None:
        return "", None
    return "", _as_json(error)


class MasoEventAdapter(AgentStreamAdapter):
    adapter_id = "maso_http"
    schema_version = 1
    spec_agent_type = AgentType.MASO
    supports_transcript_discovery = False

    def __init__(self) -> None:
        super().__init__()
        self._messages: Dict[Tuple[str, Optional[int], str], _Message] = {}
        self._turn_usage: Dict[str, _MasoTurnUsage] = {}

    def discover_source(self, session: ManagedSession) -> Optional[Path]:
        return None

    def clear_turn_state(self, ctx: NormalizeContext) -> None:
        super().clear_turn_state(ctx)
        self._turn_usage.pop(ctx.session_id, None)
        for item in list(self._messages):
            if item[0] == ctx.session_id:
                self._messages.pop(item, None)

    def migrate_turn_state(
        self,
        session_id: str,
        *,
        from_epoch: int,
        to_epoch: int,
        from_turn_id: Optional[str] = None,
        to_turn_id: Optional[str] = None,
    ) -> None:
        super().migrate_turn_state(
            session_id,
            from_epoch=from_epoch,
            to_epoch=to_epoch,
            from_turn_id=from_turn_id,
            to_turn_id=to_turn_id,
        )
        if from_epoch != to_epoch:
            matching = [
                key for key in list(self._messages) if key[0] == session_id and key[1] == from_epoch
            ]
            for key in matching:
                msg_state = self._messages.pop(key, None)
                if msg_state is not None:
                    self._messages[(session_id, to_epoch, key[2])] = msg_state
        usage_state = self._turn_usage.get(session_id)
        if usage_state is not None and usage_state.epoch == from_epoch:
            usage_state.epoch = to_epoch
            usage_state.turn_id = to_turn_id

    def _get_turn_usage(self, ctx: NormalizeContext) -> _MasoTurnUsage:
        state = self._turn_usage.get(ctx.session_id)
        if state is None or state.epoch != ctx.run_epoch or state.turn_id != ctx.turn_id:
            state = _MasoTurnUsage(epoch=ctx.run_epoch, turn_id=ctx.turn_id)
            self._turn_usage[ctx.session_id] = state
        return state

    def _record_step_usage(
        self,
        data: Dict[str, Any],
        ctx: NormalizeContext,
        *,
        agent: str,
        child: Optional[str],
        msg_index: int,
    ) -> None:
        usage = normalize_provider_usage(data, "maso")
        if usage is None:
            return
        usage_state = self._get_turn_usage(ctx)
        raw_id = data.get("id")
        call_key = (
            f"{agent}:{raw_id}"
            if isinstance(raw_id, str) and raw_id
            else f"{agent}:idx:{msg_index}"
        )
        if call_key in usage_state.seen_call_keys:
            return
        usage_state.seen_call_keys.add(call_key)
        model = usage.get("model")
        if isinstance(model, str) and model:
            usage_state.last_model = model
            usage_state.by_model[model] = (
                accumulate_provider_usage(usage_state.by_model.get(model), usage, source="maso")
                or usage
            )
        if child is not None:
            usage_state.children[child] = (
                accumulate_provider_usage(usage_state.children.get(child), usage, source="maso")
                or usage
            )
        else:
            usage_state.main = accumulate_provider_usage(usage_state.main, usage, source="maso")

    def consume_turn_usage(self, ctx: NormalizeContext) -> Optional[Dict[str, Any]]:
        return self._consume_turn_usage(ctx)

    def _consume_turn_usage(self, ctx: NormalizeContext) -> Optional[Dict[str, Any]]:
        usage_state = self._turn_usage.pop(ctx.session_id, None)
        if usage_state is None:
            return None
        return combine_turn_usage_breakdown(
            usage_state.main,
            usage_state.children,
            by_model=usage_state.by_model,
            source="maso",
            model=usage_state.last_model,
        )

    def normalize_line(self, raw: Dict[str, Any], ctx: NormalizeContext) -> List[AgentStreamEvent]:
        kind = raw.get("type")
        data = raw.get("data")
        if not isinstance(data, dict):
            return []
        root = raw.get("root_agent_id")
        agent = data.get("agent_id", root)
        if not isinstance(agent, str) or not agent or not isinstance(root, str):
            return []
        child = agent if agent != root else None
        key = (ctx.session_id, ctx.run_epoch, agent)
        # Stop fences SSE before a terminal record can clean up this adapter.
        # Retain only the current epoch when the next turn begins.
        for item in list(self._messages):
            if item[0] == ctx.session_id and item[1] != ctx.run_epoch:
                self._messages.pop(item, None)
        state = self._messages.setdefault(key, _Message())

        def event(
            event_type: AgentStreamEventType,
            payload: Dict[str, Any],
            *,
            message_id: Optional[str] = None,
            call_id: Optional[str] = None,
        ) -> AgentStreamEvent:
            return ctx.event(
                event_type,
                payload,
                message_id=message_id,
                call_id=call_id,
                sub_thread_id=child,
            )

        def text_delta(field: str, text: Any, offset: Any = None) -> List[AgentStreamEvent]:
            if not isinstance(text, str) or not text:
                return []
            previous = getattr(state, field)
            if offset is None:
                # Authoritative response snapshot. A gap in volatile tokens is
                # repaired by its suffix; a rewritten prefix cannot be appended.
                if not text.startswith(previous):
                    return []
                delta = text[len(previous) :]
            else:
                if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                    return []
                if offset > len(previous):
                    return []  # await the authoritative response snapshot
                overlap = min(len(text), len(previous) - offset)
                if previous[offset : offset + overlap] != text[:overlap]:
                    return []
                delta = text[overlap:]
            if not delta:
                return []
            setattr(state, field, previous + delta)
            role = "assistant" if field == "content" else "thinking"
            return [
                event(
                    (
                        AgentStreamEventType.TEXT_DELTA
                        if field == "content"
                        else AgentStreamEventType.THINKING_DELTA
                    ),
                    {"text": delta},
                    message_id=f"{ctx.turn_id}:maso:{agent}:{state.index}:{role}",
                )
            ]

        if kind == "turn_start":
            self._messages[key] = _Message(index=state.index + 1)
            return []
        if kind == "llm_token":
            return text_delta(
                "reasoning", data.get("reasoning"), data.get("reasoning_offset")
            ) + text_delta("content", data.get("content"), data.get("content_offset"))
        if kind in {"post_llm_response", "turn_end"}:
            # Current MASO sends content in post_llm_response, even when no
            # llm_token was emitted. Retain content-bearing turn_end support
            # for older services; both snapshots share suffix deduplication.
            if data.get("dropped") is True:
                return []
            self._record_step_usage(data, ctx, agent=agent, child=child, msg_index=state.index)
            return text_delta("reasoning", data.get("reasoning_content")) + text_delta(
                "content", data.get("content")
            )
        if kind in {"tool_use", "tool_result"}:
            call = data.get("tool_call_id")
            if not isinstance(call, str) or not call:
                return []
            payload: Dict[str, Any] = {"tool_call_id": call, "name": data.get("tool", "unknown")}
            if kind == "tool_use":
                args = data.get("args", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {"input": args}
                payload["args"] = args if isinstance(args, dict) else {"input": args}
                return [event(AgentStreamEventType.TOOL_CALL_STARTED, payload, call_id=call)]
            payload.update(
                {
                    "result": data.get("output", ""),
                    "status": "failed" if data.get("success") is False else "completed",
                }
            )
            return [event(AgentStreamEventType.TOOL_CALL_COMPLETED, payload, call_id=call)]
        if kind in {"context_condensing", "context_condensed"}:
            # The summary is model context, never another assistant message.
            # context_condensed even precedes the actual in-place splice in
            # MASO 0.7.3, so re-fetching history here would race the mutation.
            text = "Condensing context…" if kind == "context_condensing" else "Context condensed"
            if data.get("error"):
                text = "Context condensation failed"
            elif data.get("info"):
                text = str(data["info"])
            return [
                event(
                    AgentStreamEventType.STATUS,
                    {
                        "text": text,
                        "provider_status": kind,
                        "snapshot": True,
                    },
                    message_id=f"{ctx.turn_id}:maso:{agent}:condense",
                )
            ]
        if kind == "status_record":
            state_str = str(data.get("state") or "").strip().lower()
            is_retrying = data.get("active") is True or state_str == "retrying"
            if not is_retrying and state_str != "recovered":
                return []
            raw_key = data.get("key")
            record_key = (
                raw_key.strip() if isinstance(raw_key, str) and raw_key.strip() else "keep_alive"
            )
            raw_label = data.get("label")
            label = (
                raw_label.strip().rstrip("….")
                if isinstance(raw_label, str) and raw_label.strip()
                else ("Reconnecting" if is_retrying else "Reconnected")
            )
            raw_detail = data.get("detail") or data.get("message")
            detail = (
                raw_detail.strip() if isinstance(raw_detail, str) and raw_detail.strip() else ""
            )
            text = f"{label}: {detail}" if detail else label
            retry_in = data.get("retry_in_seconds")
            if (
                is_retrying
                and isinstance(retry_in, (int, float))
                and not isinstance(retry_in, bool)
                and retry_in > 0
            ):
                text = f"{text} (retry in {int(round(retry_in))}s)"
            status_payload: Dict[str, Any] = {
                "text": text,
                "provider_status": "retrying" if is_retrying else "recovered",
                "snapshot": True,
            }
            if (
                isinstance(retry_in, (int, float))
                and not isinstance(retry_in, bool)
                and retry_in >= 0
            ):
                status_payload["retry_in_seconds"] = float(retry_in)
            retry_count = data.get("retry_count")
            if isinstance(retry_count, int) and not isinstance(retry_count, bool):
                status_payload["retry_count"] = retry_count
            return [
                event(
                    AgentStreamEventType.STATUS,
                    status_payload,
                    message_id=f"{ctx.turn_id}:maso:{agent}:status_record:{record_key}",
                )
            ]
        if kind in {"confirmation_required", "confirmation_resolved"}:
            call_id = data.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id:
                return []
            if kind == "confirmation_resolved":
                return [
                    event(
                        AgentStreamEventType.APPROVAL_RESOLVED,
                        {"tool_call_id": call_id},
                        call_id=call_id,
                    )
                ]
            args = data.get("args", "")
            details = args if isinstance(args, str) else json.dumps(args)
            prompt = f"Allow {data.get('tool', 'this tool')}?\n{details}"
            return [
                event(
                    AgentStreamEventType.APPROVAL_REQUIRED,
                    {
                        "tool_call_id": call_id,
                        "kind": "ask_question",
                        "title": "MASO tool confirmation",
                        "questions": [
                            {
                                "id": f"maso-confirm:{call_id}",
                                "prompt": prompt,
                                "options": [
                                    {"id": "Approve", "label": "Approve"},
                                    {"id": "Reject", "label": "Reject"},
                                ],
                                "allow_multiple": False,
                            }
                        ],
                    },
                    call_id=call_id,
                )
            ]
        if kind == "agent_error":
            description, evidence = _describe_error(data.get("error"))
            stop_reason = data.get("stop_reason")
            # MASO pins stop_reason to "error" whenever it fires this hook, so
            # naming it would only repeat the sentence. Anything else means the
            # contract moved and the reader should see it.
            qualifier = (
                f" (stop reason: {stop_reason})"
                if isinstance(stop_reason, str) and stop_reason not in ("", "error")
                else ""
            )
            subject = "MASO sub-agent" if child else "MASO run"
            if description:
                text = f"{subject} failed{qualifier}: {description}"
            else:
                text = f"{subject} failed{qualifier} and reported no error description."
                if not child:
                    # The only honest advice left: Hub knows nothing the user
                    # can act on, and the cause is in MASO's own logs.
                    text += " Retry the turn; if it repeats, check the MASO service logs."
            # A child failure is context inside the child's timeline, never a
            # terminal error for the parent Chat.
            failure: Dict[str, Any] = (
                {"text": text, "provider_status": "error"} if child else {"message": text}
            )
            if evidence is not None:
                failure["detail"] = evidence
            if isinstance(stop_reason, str) and stop_reason:
                failure["stop_reason"] = stop_reason
            return [
                event(
                    AgentStreamEventType.STATUS if child else AgentStreamEventType.ERROR,
                    failure,
                )
            ]
        if kind == "hub_transport_error":
            for item in list(self._messages):
                if item[:2] == key[:2]:
                    self._messages.pop(item, None)
            completed_payload: Dict[str, Any] = {"status": "failed", "delivery_uncertain": True}
            if ctx.turn_id:
                completed_payload["quarantined_turn_id"] = ctx.turn_id
            usage = self._consume_turn_usage(ctx)
            if usage is not None:
                completed_payload["usage"] = usage
            return [
                event(
                    AgentStreamEventType.ERROR, {"message": data.get("error", "MASO stream failed")}
                ),
                event(AgentStreamEventType.TURN_COMPLETED, completed_payload),
            ]
        if kind in {"agent_start", "agent_end"} and child:
            reason = data.get("stop_reason")
            lifecycle = (
                "active"
                if kind == "agent_start"
                else (
                    "cancelled"
                    if reason == "aborted"
                    else "failed" if reason == "error" else "completed"
                )
            )
            return [
                event(
                    AgentStreamEventType.STATUS,
                    {
                        "provider_status": "subagent_lifecycle",
                        "subagent_status": lifecycle,
                        "text": f"MASO sub-agent {lifecycle}",
                    },
                )
            ]
        if kind == "hub_tree_started" and not child:
            # The manager adopts this only when no Hub turn is already active.
            # Native SendMessage can wake a root after display quiescence.
            return [event(AgentStreamEventType.TURN_STARTED, {"source": "provider"})]
        if kind == "hub_tree_settled" and not child:
            reason = data.get("stop_reason")
            status = (
                "interrupted"
                if reason == "aborted"
                else "failed" if reason == "error" else "completed"
            )
            for item in list(self._messages):
                if item[:2] == key[:2]:
                    self._messages.pop(item, None)
            settled_payload: Dict[str, Any] = {"status": status, "stop_reason": reason}
            usage = self._consume_turn_usage(ctx) or normalize_provider_usage(data, "maso")
            if usage is not None:
                settled_payload["usage"] = usage
            return [event(AgentStreamEventType.TURN_COMPLETED, settled_payload)]
        return []
