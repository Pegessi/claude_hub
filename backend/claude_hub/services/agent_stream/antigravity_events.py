"""Normalize the Antigravity CLI's (agy) stream-json events.

agy emits three top-level record kinds on stdout::

    {"event": "init", "conversation_id": "...", "init": {...}}
    {"event": "step_update", "step_index": N, "state": "ACTIVE|DONE",
     "step_type": "user_input|agent_response|tool",
     "text_delta"?: "...",                 # final assistant text (agent_response)
     "tool_name"?: "run_command",
     "tool_info"?: {"name", "parameters", "output"},
     "usage"?: {...}}
    {"event": "result", "result": {
       "status": "SUCCESS|ERROR", "response": "...", "error": "...",
       "num_turns": 1, "usage": {...}}}

In addition, ``AntigravitySession`` emits synthetic ``retry_status`` records when
recovering from transient upstream interruptions within the same Hub turn.

There is no transcript file: this is a stdout-only adapter like MASO's SSE
adapter (``supports_transcript_discovery=False``).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ...models import (
    AgentStreamEvent,
    AgentStreamEventType,
    AgentType,
    ManagedSession,
)
from ...models.agent_stream import normalize_provider_usage
from .base import AgentStreamAdapter, NormalizeContext, is_substantive_answer

_USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "total_tokens",
)

# agy records retryable model/SSE errors in the conversation trajectory as
# ``step_type=17`` ("API error (attempt N): ...") and retries in place.
# However, ``steps.BuildJSONOutput`` scans the entire conversation's steps via
# ``LastStepError`` without scoping to the current turn or checking whether a
# final ``agent_response`` succeeded after the retry, contaminating ``result``
# on completed turns with ``status="ERROR"`` and the stale retry message.
_TRANSIENT_RETRY_ERROR_RE = re.compile(r"^API error \(attempt \d+\):\s", re.IGNORECASE)
_STREAM_GENERATE_EOF_RE = re.compile(
    r"streamGenerateContent(?:\?alt=sse)?[\"']?:\s*(?:unexpected\s+)?EOF\b",
    re.IGNORECASE,
)
# ``printmode.postResponseFailure`` appends this suffix when an error step
# occurred AFTER the last response-bearing step in the turn.
_TRUNCATED_RESPONSE_SUFFIX = "(response may be truncated)"

# Non-retryable error patterns: authentication, location/eligibility,
# permissions/Solo Mode, quota/rate-limits, invalid arguments/models, and
# explicit user cancellations must fail immediately without automatic retry.
_NON_RETRYABLE_ERROR_MARKERS = (
    "authentication failed",
    "skipping keyring auth",
    "not logged in",
    "please log in",
    "please sign in",
    "login required",
    "unauthenticated",
    "unauthorized",
    "invalid_grant",
    "invalid credentials",
    "token expired",
    "certificate verify failed",
    "x509:",
    "tls:",
    "not currently available in your location",
    "unsupported_location",
    "ineligible",
    "eligibility",
    "location is not supported",
    "region is not supported",
    "permission_denied",
    "permission denied",
    "forbidden",
    "headless mode cannot prompt",
    "could not prompt for tool permission",
    "enable solo mode",
    "failed to decode stream input",
    "resource_exhausted",
    "quota exceeded",
    "quota exhausted",
    "out of quota",
    "usage limit",
    "rate limit",
    "rate_limit",
    "too many requests",
    "billing",
    "payment required",
    "insufficient_quota",
    "invalid_argument",
    "invalid argument",
    "bad request",
    "invalid model",
    "unknown model",
    "unsupported model",
    "model not found",
    "model_not_found",
    "file not found",
    "binary not found",
    "command not found",
    "no such file or directory",
    "unknown flag",
    "invalid flag",
    "unrecognized result status",
    "context canceled",
    "context cancelled",
    "operation was canceled",
    "operation was cancelled",
    "request canceled",
    "request cancelled",
    "user cancelled",
    "user canceled",
)
_NON_RETRYABLE_STATUS_CODE_RE = re.compile(
    r"\b(?:http|code|status)\s*[:=]?\s*(?:400|401|403|429)\b",
    re.IGNORECASE,
)
_NON_RETRYABLE_MODEL_RE = re.compile(
    r"\bmodel\b[^.\n]{0,80}\b(?:not found|not supported|invalid|unknown|does not exist)\b",
    re.IGNORECASE,
)

# Retryable transient upstream/transport error patterns:
# 1) Upstream transient NOT_FOUND (HTTP 404 / gRPC NotFound on streamGenerateContent)
# 2) Upstream/stream timeouts (DEADLINE_EXCEEDED / context deadline exceeded / stream idle timeout)
# 3) Stream/connection drops (EOF / unexpected EOF / connection reset / proxy EOF / HTTP/2 reset)
# 4) Upstream 5xx (UNAVAILABLE 503 / INTERNAL 500 / BAD_GATEWAY 502 / GATEWAY_TIMEOUT 504)
# 5) Non-cancelled abnormal process exit
_RETRYABLE_TRANSIENT_MARKERS = (
    "not_found",
    "notfound",
    "requested entity was not found",
    "deadline_exceeded",
    "deadline exceeded",
    "context deadline exceeded",
    "stream idle timeout",
    "idle timeout",
    "timed out",
    "timeout",
    "etimedout",
    "connection reset",
    "econnreset",
    "connection refused",
    "econnrefused",
    "connection closed",
    "connection lost",
    "closed idle connection",
    "server closed",
    "broken pipe",
    "epipe",
    "eai_again",
    "temporary failure in name resolution",
    "transport is closing",
    "stream error",
    "rst_stream",
    "client connection lost",
    "proxy error",
    "proxy eof",
    "bad gateway",
    "gateway timeout",
    "service unavailable",
    "internal error",
    "internal server error",
    "(response may be truncated)",
)
_RETRYABLE_TRANSIENT_RE = re.compile(
    r"(?:"
    r"\beof\b"
    r"|\bunavailable\b"
    r"|\binternal\b"
    r"|\b(?:http|code|status)\s*[:=]?\s*(?:404|408|500|502|503|504)\b"
    r"|\b50[0234]\s+(?:internal|bad gateway|service unavailable|gateway timeout)\b"
    r"|\bprovider exited with code (?!0\b)-?\d+\b"
    r")",
    re.IGNORECASE,
)

# Account-verification challenge.
#
# Upstream ``streamGenerateContent`` intermittently answers a fully
# authenticated consumer account with
# ``PERMISSION_DENIED (code 403): Verify your account to continue.`` The
# official ``agy`` CLI maps that response to the bare result error
# ``"Verification Required"`` (its ``AuthResult_VerificationRequired`` path)
# and, unlike its 408/429 handling, performs no in-process retry. The
# challenge is transient: the next freshly spawned ``agy`` process, reusing
# the same OAuth token with no re-login, serves normally again. We therefore
# treat only this narrowly-scoped challenge as recoverable and let the
# bounded in-turn process rotation resume the saved conversation. A genuine
# permission denial that does not carry the verify wording stays
# non-retryable via ``_NON_RETRYABLE_ERROR_MARKERS`` / the 403 status rule.
_VERIFICATION_REQUIRED_MARKERS = (
    "verification required",
    "verify your account to continue",
    "verify your account in your browser",
    "complete verification in your browser",
)
_VERIFICATION_REQUIRED_RE = re.compile(
    r"\bverification\s+required\b",
    re.IGNORECASE,
)


def _is_account_verification_challenge(error_message: str) -> bool:
    """Whether ``error_message`` is the transient upstream verify-account 403.

    Matches both the bare ``agy`` result error ``"Verification Required"`` and
    the detailed transport form
    ``PERMISSION_DENIED (code 403): Verify your account to continue.`` so the
    same classification holds whether the text arrives on a ``result`` record
    or a stderr diagnostic.
    """
    if not isinstance(error_message, str):
        return False
    lowered = error_message.strip().lower()
    if not lowered:
        return False
    if any(marker in lowered for marker in _VERIFICATION_REQUIRED_MARKERS):
        return True
    return bool(_VERIFICATION_REQUIRED_RE.search(lowered))


@dataclass
class _UsageState:
    turn_key: Optional[Tuple[Optional[int], Optional[str]]] = None
    steps: Dict[int, Dict[str, int]] = field(default_factory=dict)
    retry_usage: Dict[str, int] = field(default_factory=dict)
    retry_attempt: int = 0
    seen_step_indices: Set[int] = field(default_factory=set)
    prior_step_indices: Set[int] = field(default_factory=set)
    open_tool_calls: Dict[int, Tuple[str, str]] = field(default_factory=dict)
    active_subagents: Dict[str, Optional[str]] = field(default_factory=dict)
    conversation_id: Optional[str] = None
    previous_num_turns: Optional[int] = None
    previous_usage: Optional[Dict[str, int]] = None
    saw_tool_step: bool = False
    post_tool_text: str = ""
    saw_error_step: bool = False
    saw_error_after_response: bool = False

    def reset_turn_tracking(self) -> None:
        self.steps.clear()
        self.retry_usage.clear()
        self.retry_attempt = 0
        self.seen_step_indices.clear()
        self.prior_step_indices.clear()
        self.open_tool_calls.clear()
        self.active_subagents.clear()
        self.saw_tool_step = False
        self.post_tool_text = ""
        self.saw_error_step = False
        self.saw_error_after_response = False


class AntigravityEventAdapter(AgentStreamAdapter):
    adapter_id = "antigravity-native"
    schema_version = 1
    spec_agent_type = AgentType.ANTIGRAVITY
    supports_transcript_discovery = False

    def __init__(self) -> None:
        super().__init__()
        self._usage_states: Dict[str, _UsageState] = {}

    def discover_source(self, session: ManagedSession) -> Optional[Path]:
        return None

    def clear_turn_state(self, ctx: NormalizeContext) -> None:
        super().clear_turn_state(ctx)
        state = self._usage_states.get(ctx.session_id)
        if state is not None:
            state.reset_turn_tracking()

    def normalize_line(self, raw: Dict[str, Any], ctx: NormalizeContext) -> List[AgentStreamEvent]:
        if not isinstance(raw, dict):
            return []
        kind = raw.get("event")
        if kind == "init":
            state = self._usage_state(ctx)
            if state.retry_attempt > 0 or state.steps:
                self._fold_attempt_usage(state, None, None)
            else:
                state.steps.clear()
                state.saw_tool_step = False
            state.previous_num_turns = None
            state.previous_usage = None
            state.post_tool_text = ""
            state.saw_error_step = False
            state.saw_error_after_response = False
            conversation_id = raw.get("conversation_id")
            state.conversation_id = (
                conversation_id if isinstance(conversation_id, str) and conversation_id else None
            )
            return []
        if kind == "retry_status":
            retry = raw.get("retry")
            if isinstance(retry, dict):
                return self._normalize_retry_status(retry, ctx)
            return []
        if kind == "step_update":
            step = raw.get("step_update")
            if isinstance(step, dict):
                return self._normalize_step(step, ctx)
            return []
        if kind == "result":
            return self._normalize_result(raw, ctx)
        return []

    # ── retry_status ────────────────────────────────────────────────────────

    def _normalize_retry_status(
        self, raw: Dict[str, Any], ctx: NormalizeContext
    ) -> List[AgentStreamEvent]:
        events: List[AgentStreamEvent] = []
        turn_state = self._usage_state(ctx)
        conversation_id = raw.get("conversation_id")
        if isinstance(conversation_id, str) and conversation_id:
            turn_state.conversation_id = conversation_id
        self._fold_attempt_usage(turn_state, raw.get("usage"), raw.get("num_turns"))

        raw_error = raw.get("error")
        error_detail = (
            raw_error.strip()
            if isinstance(raw_error, str) and raw_error.strip()
            else "transient upstream error"
        )
        for _step_idx, (open_call_id, tool_name) in list(turn_state.open_tool_calls.items()):
            events.append(
                ctx.event(
                    AgentStreamEventType.TOOL_CALL_COMPLETED,
                    {
                        "tool_call_id": open_call_id,
                        "name": tool_name,
                        "result": f"Interrupted by transient error: {error_detail}",
                        "status": "failed",
                    },
                    call_id=open_call_id,
                )
            )
        turn_state.open_tool_calls.clear()
        for sub_id, sub_name in list(turn_state.active_subagents.items()):
            events.append(
                self._emit_subagent_lifecycle(
                    ctx,
                    subagent_thread=sub_id,
                    status="cancelled",
                    subagent_name=sub_name,
                )
            )
        turn_state.active_subagents.clear()
        turn_state.prior_step_indices.update(turn_state.seen_step_indices)
        turn_state.seen_step_indices.clear()
        turn_state.retry_attempt += 1
        turn_state.post_tool_text = ""
        turn_state.saw_error_step = False
        turn_state.saw_error_after_response = False
        self._reset_message_state(ctx)

        attempt = raw.get("attempt")
        max_attempts = raw.get("max_attempts")
        attempt_num = (
            attempt
            if isinstance(attempt, int) and not isinstance(attempt, bool) and attempt > 0
            else turn_state.retry_attempt
        )
        max_num = (
            max_attempts
            if isinstance(max_attempts, int)
            and not isinstance(max_attempts, bool)
            and max_attempts > 0
            else 2
        )
        resumed = bool(raw.get("resumed"))
        continuation = bool(raw.get("continuation"))
        delay = raw.get("delay_seconds")
        action_desc = "resuming conversation" if resumed else "restarting"
        text = (
            f"Antigravity transient error ({error_detail}); "
            f"{action_desc} and retrying ({attempt_num}/{max_num})..."
        )
        status_payload: Dict[str, Any] = {
            "text": text,
            "provider_status": "retrying",
            "attempt": attempt_num,
            "max_attempts": max_num,
            "retry_count": attempt_num,
            "error": error_detail,
            "resumed": resumed,
            "continuation": continuation,
        }
        if isinstance(delay, (int, float)) and not isinstance(delay, bool) and delay >= 0:
            status_payload["retry_in_seconds"] = float(delay)
        events.append(ctx.event(AgentStreamEventType.STATUS, status_payload))
        return events

    def _fold_attempt_usage(
        self,
        state: _UsageState,
        raw_usage: Any,
        raw_turns: Any,
    ) -> None:
        attempt_usage: Optional[Dict[str, int]] = None
        cumulative = _usage_counters(raw_usage)
        num_turns = (
            raw_turns
            if isinstance(raw_turns, int) and not isinstance(raw_turns, bool) and raw_turns > 0
            else None
        )
        if state.steps:
            attempt_usage = {
                key: sum(step[key] for step in state.steps.values()) for key in _USAGE_FIELDS
            }
            state.prior_step_indices.update(state.steps.keys())
            state.steps.clear()
        elif cumulative is not None:
            if num_turns == 1 and state.previous_usage is None:
                attempt_usage = cumulative
            elif (
                state.conversation_id is not None
                and num_turns is not None
                and state.previous_num_turns == num_turns - 1
                and state.previous_usage is not None
                and all(cumulative[key] >= state.previous_usage[key] for key in _USAGE_FIELDS)
            ):
                attempt_usage = {
                    key: cumulative[key] - state.previous_usage[key] for key in _USAGE_FIELDS
                }
        if cumulative is not None:
            state.previous_num_turns = num_turns
            state.previous_usage = cumulative
        if attempt_usage is not None:
            for key in _USAGE_FIELDS:
                state.retry_usage[key] = state.retry_usage.get(key, 0) + attempt_usage[key]

    # ── step_update ─────────────────────────────────────────────────────────

    def _normalize_step(self, raw: Dict[str, Any], ctx: NormalizeContext) -> List[AgentStreamEvent]:
        events: List[AgentStreamEvent] = []
        step_index = raw.get("step_index")
        step_type = raw.get("step_type")
        state = raw.get("state")
        if not isinstance(step_index, int) or isinstance(step_index, bool) or step_index < 0:
            return []
        turn_state = self._usage_state(ctx)
        turn_state.seen_step_indices.add(step_index)
        usage = _usage_counters(raw.get("usage"))
        if usage is not None:
            # ACTIVE and DONE may both carry the same step's snapshot. Replacing
            # it also handles a final snapshot that differs from an early one.
            turn_state.steps[step_index] = usage
        if turn_state.retry_attempt > 0 and step_index in turn_state.prior_step_indices:
            call_id = f"agy:{ctx.turn_id or 'turn'}:r{turn_state.retry_attempt}:{step_index}"
        else:
            call_id = f"agy:{ctx.turn_id or 'turn'}:{step_index}"

        if step_type == "agent_response":
            # ``text_delta`` fragments stream on both ACTIVE (incremental
            # tokens) and the final DONE (last fragment); append each in
            # arrival order. The terminal ``result.response`` then reconciles
            # to an empty suffix instead of duplicating the answer.
            text = raw.get("text_delta")
            if isinstance(text, str) and text:
                self._append_text_delta(ctx, text)
                turn_state.post_tool_text += text
                if is_substantive_answer(turn_state.post_tool_text):
                    turn_state.saw_error_after_response = False
                events.append(ctx.event(AgentStreamEventType.TEXT_DELTA, {"text": text}))
        elif step_type in {"tool", "subagent"}:
            raw_info = raw.get("tool_info")
            tool_info: Dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
            raw_sub_info = raw.get("subagent_info")
            subagent_info: Dict[str, Any] = raw_sub_info if isinstance(raw_sub_info, dict) else {}
            default_name = "invoke_subagent" if step_type == "subagent" else "tool"
            name = str(raw.get("tool_name") or tool_info.get("name") or default_name)
            if state in {"ACTIVE", "DONE"}:
                turn_state.saw_tool_step = True
                turn_state.post_tool_text = ""
                turn_state.saw_error_after_response = False
            if state == "ACTIVE":
                turn_state.open_tool_calls[step_index] = (call_id, name)
                args = _extract_step_tool_args(step_type, tool_info, subagent_info)
                events.append(
                    ctx.event(
                        AgentStreamEventType.TOOL_CALL_STARTED,
                        {"tool_call_id": call_id, "name": name, "args": args},
                        call_id=call_id,
                    )
                )
            elif state == "DONE":
                turn_state.open_tool_calls.pop(step_index, None)
                output = _extract_step_tool_output(step_type, tool_info, subagent_info)
                # agy's own phrase when the tool never executed. A normal
                # command that merely prints this text reports
                # "Command exited with code N" and stays completed.
                status = "failed" if output.startswith("Command failed to run") else "completed"
                events.append(
                    ctx.event(
                        AgentStreamEventType.TOOL_CALL_COMPLETED,
                        {
                            "tool_call_id": call_id,
                            "name": name,
                            "result": output,
                            "status": status,
                        },
                        call_id=call_id,
                    )
                )
                if status == "completed":
                    events.extend(
                        self._update_subagent_lifecycles_from_step(
                            ctx,
                            turn_state=turn_state,
                            step_index=step_index,
                            step_type=step_type,
                            tool_name=name,
                            tool_info=tool_info,
                            subagent_info=subagent_info,
                            output=output,
                            tool_call_id=call_id,
                        )
                    )
            elif state == "ERROR":
                turn_state.open_tool_calls.pop(step_index, None)
                output = (
                    _extract_step_tool_output(step_type, tool_info, subagent_info)
                    or f"{name} failed"
                )
                events.append(
                    ctx.event(
                        AgentStreamEventType.TOOL_CALL_COMPLETED,
                        {
                            "tool_call_id": call_id,
                            "name": name,
                            "result": output,
                            "status": "failed",
                        },
                        call_id=call_id,
                    )
                )
                turn_state.saw_error_step = True
                turn_state.saw_error_after_response = True
        elif step_type == "error_message" or state == "ERROR":
            turn_state.saw_error_step = True
            turn_state.saw_error_after_response = True
        return events

    # ── result ──────────────────────────────────────────────────────────────

    def _normalize_result(
        self, raw: Dict[str, Any], ctx: NormalizeContext
    ) -> List[AgentStreamEvent]:
        events: List[AgentStreamEvent] = []
        result = raw.get("result")
        if not isinstance(result, dict):
            result = {}

        # ``step_update.text_delta`` usually carries the final answer; if it
        # was absent for this turn, reconcile against ``result.response`` here
        # so the Chat still shows the model's reply exactly once.
        response = result.get("response")
        response_text = response if isinstance(response, str) else ""

        # agy is headless in print mode: a tool whose permission it cannot
        # prompt for is auto-denied and reported under ``denied_actions`` with
        # an empty response. A bare SUCCESS would render an empty, successful
        # turn; surface an actionable error pointing at Solo Mode instead.
        denied_names: List[str] = []
        denied = result.get("denied_actions")
        if isinstance(denied, list):
            for item in denied:
                if isinstance(item, dict):
                    label = item.get("display_name") or item.get("action")
                    if label:
                        denied_names.append(str(label))
        headless_denied = bool(denied_names) and not response_text.strip()

        turn_state = self._usage_state(ctx)
        if response_text:
            suffix = self._reconcile_text(ctx, response_text)
            if suffix:
                self._append_text_delta(ctx, suffix)
                turn_state.post_tool_text += suffix
                events.append(ctx.event(AgentStreamEventType.TEXT_DELTA, {"text": suffix}))

        has_substantive_final_reply = is_substantive_answer(
            turn_state.post_tool_text
            if turn_state.saw_tool_step
            else (turn_state.post_tool_text or response_text)
        )
        raw_error = result.get("error")
        error_text = raw_error.strip() if isinstance(raw_error, str) else ""

        status_value = str(result.get("status", "")).upper()
        if (
            status_value == "ERROR"
            and not headless_denied
            and _is_recovered_turn_result_error(
                error_text,
                has_substantive_final_reply=has_substantive_final_reply,
                saw_error_step=turn_state.saw_error_step,
                saw_error_after_response=turn_state.saw_error_after_response,
            )
        ):
            status = "completed"
        elif status_value == "ERROR" or headless_denied:
            if headless_denied:
                tools = ", ".join(dict.fromkeys(denied_names)) or "a tool"
                message = (
                    f"Antigravity could not run {tools}: headless Chat cannot prompt for "
                    "permission. Enable Solo Mode for this Chat (auto-approves tools) and retry."
                )
            else:
                message = error_text or "Antigravity turn failed"
                message = _actionable_headless_error(message)
                message = _actionable_verification_error(message)
            events.append(ctx.event(AgentStreamEventType.ERROR, {"message": message}))
            status = "failed"
        elif status_value in {"CANCELLED", "CANCELED", "INTERRUPTED"}:
            status = "cancelled"
        elif status_value == "SUCCESS":
            status = "completed"
        else:
            # Missing/unknown status with no terminal signal is a failure, not
            # a success — never let a malformed result close a turn cleanly.
            events.append(
                ctx.event(
                    AgentStreamEventType.ERROR,
                    {
                        "message": (
                            "Antigravity returned an unrecognized result status: "
                            f"{status_value or 'missing'!r}"
                        )
                    },
                )
            )
            status = "failed"

        terminal_sub_status = (
            "completed"
            if status == "completed"
            else ("cancelled" if status == "cancelled" else "failed")
        )
        for sub_id, sub_name in list(turn_state.active_subagents.items()):
            events.append(
                self._emit_subagent_lifecycle(
                    ctx,
                    subagent_thread=sub_id,
                    status=terminal_sub_status,
                    subagent_name=sub_name,
                )
            )
        turn_state.active_subagents.clear()

        completed: Dict[str, Any] = {"status": status}
        usage = self._turn_usage(result, ctx)
        if usage is not None:
            completed["usage"] = usage
        events.append(ctx.event(AgentStreamEventType.TURN_COMPLETED, completed))
        self._clear_turn_state(ctx)
        return events

    def _emit_subagent_lifecycle(
        self,
        ctx: NormalizeContext,
        *,
        subagent_thread: str,
        status: str,
        subagent_name: Optional[str] = None,
        tool_call_id: Optional[str] = None,
    ) -> AgentStreamEvent:
        normalized_thread = subagent_thread.strip()
        clean_name = (
            subagent_name.strip()
            if isinstance(subagent_name, str) and subagent_name.strip()
            else None
        )
        label_prefix = f"Sub-agent ({clean_name})" if clean_name else "Sub-agent"
        payload: Dict[str, Any] = {
            "text": f"{label_prefix} {status}",
            "provider_status": "subagent_lifecycle",
            "subagent_status": status,
            "subagent_thread": normalized_thread,
            "snapshot": True,
        }
        if tool_call_id:
            payload["tool_call_id"] = tool_call_id
        if clean_name:
            payload["subagent_name"] = clean_name
        return ctx.event(
            AgentStreamEventType.STATUS,
            payload,
            message_id=f"subagent-lifecycle:{normalized_thread}",
            sub_thread_id=normalized_thread,
        )

    def _update_subagent_lifecycles_from_step(
        self,
        ctx: NormalizeContext,
        *,
        turn_state: _UsageState,
        step_index: int,
        step_type: str,
        tool_name: str,
        tool_info: Dict[str, Any],
        subagent_info: Dict[str, Any],
        output: str,
        tool_call_id: str,
    ) -> List[AgentStreamEvent]:
        events: List[AgentStreamEvent] = []
        if step_type == "subagent" or tool_name == "invoke_subagent":
            spawned = _extract_spawned_subagents(
                tool_info=tool_info,
                subagent_info=subagent_info,
                output=output,
                step_index=step_index,
            )
            for sub_id, sub_name, _log_path in spawned:
                turn_state.active_subagents[sub_id] = sub_name
                events.append(
                    self._emit_subagent_lifecycle(
                        ctx,
                        subagent_thread=sub_id,
                        status="active",
                        subagent_name=sub_name,
                        tool_call_id=tool_call_id,
                    )
                )
            return events

        if tool_name == "send_message":
            recipient = _extract_send_message_recipient(tool_info, output)
            if recipient:
                sub_name = turn_state.active_subagents.get(recipient)
                turn_state.active_subagents[recipient] = sub_name
                events.append(
                    self._emit_subagent_lifecycle(
                        ctx,
                        subagent_thread=recipient,
                        status="active",
                        subagent_name=sub_name,
                        tool_call_id=tool_call_id,
                    )
                )
            return events

        if tool_name == "manage_subagents":
            action, target_ids, listed_states = _extract_manage_subagents_changes(tool_info, output)
            if action == "kill" or "Successfully killed" in output:
                kill_ids = target_ids or list(turn_state.active_subagents.keys())
                for cid in kill_ids:
                    sub_name = turn_state.active_subagents.pop(cid, None)
                    events.append(
                        self._emit_subagent_lifecycle(
                            ctx,
                            subagent_thread=cid,
                            status="cancelled",
                            subagent_name=sub_name,
                            tool_call_id=tool_call_id,
                        )
                    )
            elif listed_states:
                for cid, state_str, role in listed_states:
                    if state_str in {"running", "active", "working"}:
                        name = role or turn_state.active_subagents.get(cid)
                        turn_state.active_subagents[cid] = name
                        events.append(
                            self._emit_subagent_lifecycle(
                                ctx,
                                subagent_thread=cid,
                                status="active",
                                subagent_name=name,
                                tool_call_id=tool_call_id,
                            )
                        )
                    elif (
                        state_str in {"killed", "cancelled", "canceled", "errored", "failed"}
                        and cid in turn_state.active_subagents
                    ):
                        name = turn_state.active_subagents.pop(cid, None) or role
                        sub_status = "failed" if state_str in {"errored", "failed"} else "cancelled"
                        events.append(
                            self._emit_subagent_lifecycle(
                                ctx,
                                subagent_thread=cid,
                                status=sub_status,
                                subagent_name=name,
                                tool_call_id=tool_call_id,
                            )
                        )
        return events

    def _usage_state(self, ctx: NormalizeContext) -> _UsageState:
        state = self._usage_states.get(ctx.session_id)
        if state is None:
            state = _UsageState()
            self._usage_states[ctx.session_id] = state
        turn_key = (ctx.run_epoch, ctx.turn_id)
        if state.turn_key != turn_key:
            # A cancelled turn may have no result; its steps must not leak into
            # the next turn. Conversation totals survive ordinary turn changes.
            state.turn_key = turn_key
            state.reset_turn_tracking()
        return state

    def consume_turn_usage(self, ctx: NormalizeContext) -> Optional[Dict[str, Any]]:
        return self._turn_usage({}, ctx)

    def _turn_usage(
        self, result: Dict[str, Any], ctx: NormalizeContext
    ) -> Optional[Dict[str, Any]]:
        state = self._usage_state(ctx)
        cumulative = _usage_counters(result.get("usage"))
        raw_turns = result.get("num_turns")
        num_turns = (
            raw_turns
            if isinstance(raw_turns, int) and not isinstance(raw_turns, bool) and raw_turns > 0
            else None
        )
        conversation_id = result.get("conversation_id")
        if not isinstance(conversation_id, str) or not conversation_id:
            conversation_id = state.conversation_id
        attempt_usage: Optional[Dict[str, int]] = None
        if state.steps:
            attempt_usage = {
                key: sum(step[key] for step in state.steps.values()) for key in _USAGE_FIELDS
            }
        elif cumulative is not None:
            if num_turns == 1 and (
                state.previous_usage is None or conversation_id != state.conversation_id
            ):
                attempt_usage = cumulative
            elif (
                conversation_id is not None
                and conversation_id == state.conversation_id
                and num_turns is not None
                and state.previous_num_turns == num_turns - 1
                and state.previous_usage is not None
                and all(cumulative[key] >= state.previous_usage[key] for key in _USAGE_FIELDS)
            ):
                attempt_usage = {
                    key: cumulative[key] - state.previous_usage[key] for key in _USAGE_FIELDS
                }
        usage: Optional[Dict[str, int]] = None
        if state.retry_usage and attempt_usage is not None:
            usage = {
                key: state.retry_usage.get(key, 0) + attempt_usage[key] for key in _USAGE_FIELDS
            }
        elif state.retry_usage:
            usage = {key: state.retry_usage.get(key, 0) for key in _USAGE_FIELDS}
        else:
            usage = attempt_usage
        # result.usage is conversation-cumulative, including after --conversation
        # resume. Without per-step usage or a contiguous baseline it is unknown,
        # not a new charge for the entire earlier conversation.
        state.conversation_id = conversation_id
        state.previous_num_turns = num_turns
        state.previous_usage = cumulative
        state.reset_turn_tracking()
        return _normalize_usage(usage) if usage is not None else None


_CREATED_SUBAGENT_CONV_ID_RE = re.compile(r'"conversation(?:Id|_id)"\s*:\s*"([^"\s]+)"')
_CREATED_SUBAGENT_LOG_URI_RE = re.compile(r'"log(?:AbsoluteUri|_uri)"\s*:\s*"([^"\s]+)"')
_SEND_MESSAGE_RECIPIENT_RE = re.compile(r'Message sent to\s+"([^"\s]+)"')


def _strip_json_quotes(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, str):
                cleaned = parsed.strip()
        except Exception:
            cleaned = cleaned[1:-1].strip()
    return cleaned or None


def _extract_step_tool_args(
    step_type: str,
    tool_info: Dict[str, Any],
    subagent_info: Dict[str, Any],
) -> Dict[str, Any]:
    params = tool_info.get("parameters")
    if isinstance(params, dict) and params:
        return dict(params)
    if step_type == "subagent":
        raw_subs = subagent_info.get("subagents")
        if isinstance(raw_subs, list):
            subs = [item for item in raw_subs if isinstance(item, dict)]
            if len(subs) == 1:
                sub = subs[0]
                args: Dict[str, Any] = {}
                for key in (
                    "role",
                    "type_name",
                    "initial_prompt",
                    "conversation_id",
                    "workspace_uris",
                ):
                    val = sub.get(key)
                    if val is not None and val != "":
                        args[key] = val
                if args:
                    return args
            elif subs:
                return {"subagents": subs}
    if params is None:
        return {}
    if isinstance(params, dict):
        return dict(params)
    return {"input": params}


def _extract_step_tool_output(
    step_type: str,
    tool_info: Dict[str, Any],
    subagent_info: Dict[str, Any],
) -> str:
    output = tool_info.get("output")
    if isinstance(output, str) and output:
        return output
    if output is not None and output != "":
        return str(output)
    if step_type == "subagent":
        raw_subs = subagent_info.get("subagents")
        if isinstance(raw_subs, list):
            subs = [item for item in raw_subs if isinstance(item, dict)]
            if subs:
                summaries: List[Dict[str, Any]] = []
                for sub in subs:
                    entry: Dict[str, Any] = {}
                    for key in (
                        "conversation_id",
                        "role",
                        "type_name",
                        "log_uri",
                        "workspace_uris",
                    ):
                        val = sub.get(key)
                        if val is not None and val != "":
                            entry[key] = val
                    if entry:
                        summaries.append(entry)
                if len(summaries) == 1:
                    return "Created the following subagent:\n" + json.dumps(
                        summaries[0], ensure_ascii=False, indent=2
                    )
                if summaries:
                    return "Created the following subagents:\n" + json.dumps(
                        summaries, ensure_ascii=False, indent=2
                    )
    return ""


def _extract_spawned_subagents(
    *,
    tool_info: Dict[str, Any],
    subagent_info: Dict[str, Any],
    output: str,
    step_index: int,
) -> List[Tuple[str, Optional[str], Optional[Path]]]:
    """Return ``[(conversation_id, role_or_type, transcript_path)]`` for spawned subagents."""
    params = tool_info.get("parameters")
    params_dict = params if isinstance(params, dict) else {}
    param_role = _strip_json_quotes(
        params_dict.get("Role")
        or params_dict.get("role")
        or params_dict.get("TypeName")
        or params_dict.get("type_name")
    )

    results: List[Tuple[str, Optional[str], Optional[Path]]] = []
    seen_ids: Set[str] = set()
    raw_subs = subagent_info.get("subagents")
    if isinstance(raw_subs, list):
        for item in raw_subs:
            if not isinstance(item, dict):
                continue
            cid = _strip_json_quotes(item.get("conversation_id") or item.get("conversationId"))
            if not cid or cid in seen_ids:
                continue
            seen_ids.add(cid)
            role = _strip_json_quotes(item.get("role") or item.get("type_name")) or param_role
            log_uri = _strip_json_quotes(item.get("log_uri") or item.get("logAbsoluteUri"))
            log_path = Path(log_uri[7:]) if log_uri and log_uri.startswith("file://") else None
            results.append((cid, role, log_path))

    if isinstance(output, str) and output:
        log_matches = _CREATED_SUBAGENT_LOG_URI_RE.findall(output)
        for idx, cid in enumerate(_CREATED_SUBAGENT_CONV_ID_RE.findall(output)):
            clean_cid = cid.strip()
            if not clean_cid or clean_cid in seen_ids:
                continue
            seen_ids.add(clean_cid)
            log_uri = log_matches[idx] if idx < len(log_matches) else None
            log_path = Path(log_uri[7:]) if log_uri and log_uri.startswith("file://") else None
            results.append((clean_cid, param_role, log_path))

    if not results:
        results.append((f"subagent:{step_index}", param_role, None))
    return results


def _extract_send_message_recipient(tool_info: Dict[str, Any], output: str) -> Optional[str]:
    params = tool_info.get("parameters")
    if isinstance(params, dict):
        recipient = _strip_json_quotes(params.get("Recipient") or params.get("recipient"))
        if recipient:
            return recipient
    if isinstance(output, str) and output:
        m = _SEND_MESSAGE_RECIPIENT_RE.search(output)
        if m:
            return m.group(1).strip() or None
    return None


def _extract_manage_subagents_changes(
    tool_info: Dict[str, Any], output: str
) -> Tuple[str, List[str], List[Tuple[str, str, Optional[str]]]]:
    params = tool_info.get("parameters")
    params_dict = params if isinstance(params, dict) else {}
    action = (
        _strip_json_quotes(params_dict.get("Action") or params_dict.get("action")) or ""
    ).lower()
    target_ids: List[str] = []
    raw_ids = params_dict.get("ConversationIds") or params_dict.get("conversation_ids")
    if isinstance(raw_ids, list):
        for item in raw_ids:
            cleaned = _strip_json_quotes(item)
            if cleaned:
                target_ids.append(cleaned)
    elif isinstance(raw_ids, str) and raw_ids.strip():
        try:
            parsed = json.loads(raw_ids)
            if isinstance(parsed, list):
                for item in parsed:
                    cleaned = _strip_json_quotes(item)
                    if cleaned:
                        target_ids.append(cleaned)
        except Exception:
            cleaned = _strip_json_quotes(raw_ids)
            if cleaned:
                target_ids.append(cleaned)

    listed_states: List[Tuple[str, str, Optional[str]]] = []
    if isinstance(output, str) and "[" in output and "]" in output:
        start = output.find("[")
        end = output.rfind("]")
        if 0 <= start < end:
            try:
                parsed_list = json.loads(output[start : end + 1])
                if isinstance(parsed_list, list):
                    for item in parsed_list:
                        if not isinstance(item, dict):
                            continue
                        cid = _strip_json_quotes(
                            item.get("conversationId") or item.get("conversation_id")
                        )
                        st = (
                            _strip_json_quotes(item.get("state") or item.get("status")) or ""
                        ).lower()
                        role = _strip_json_quotes(item.get("role") or item.get("type_name"))
                        if cid and st:
                            listed_states.append((cid, st, role))
            except Exception:
                pass
    return action, target_ids, listed_states


def _has_non_retryable_antigravity_error(error_message: str) -> bool:
    """Whether ``error_message`` indicates a permanent/fatal condition that must not retry."""
    if not isinstance(error_message, str):
        return False
    lowered = error_message.strip().lower()
    if not lowered:
        return False
    # The transient verify-account 403 also carries PERMISSION_DENIED/403 and
    # would otherwise match the generic fatal markers below. It is recoverable
    # via in-turn process rotation, so classify it first.
    if _is_account_verification_challenge(lowered):
        return False
    if any(marker in lowered for marker in _NON_RETRYABLE_ERROR_MARKERS):
        return True
    if _NON_RETRYABLE_STATUS_CODE_RE.search(lowered):
        return True
    if _NON_RETRYABLE_MODEL_RE.search(lowered):
        return True
    return False


def _is_retryable_antigravity_error(error_message: str) -> bool:
    """Whether ``error_message`` matches the transient Antigravity retry whitelist.

    Covers upstream transient ``NOT_FOUND`` (code 404), timeouts
    (``DEADLINE_EXCEEDED`` / ``stream idle timeout``), stream/connection drops
    (``EOF`` / ``connection reset`` / proxy EOF), upstream 5xx
    (``UNAVAILABLE`` / ``INTERNAL``), the intermittent account-verification
    challenge (``Verification Required`` / HTTP 403
    ``Verify your account to continue``), and non-cancelled abnormal process
    exits, while strictly excluding authentication failures,
    location/eligibility restrictions, ordinary tool permission denials, quota
    exhaustion, and invalid models.
    """
    if not isinstance(error_message, str):
        return False
    lowered = error_message.strip().lower()
    if not lowered:
        return False
    # Checked before the fatal-marker guard because the verify challenge is a
    # 403/PERMISSION_DENIED response that is nonetheless transient and
    # recoverable; ``_has_non_retryable_antigravity_error`` already exempts it.
    if _is_account_verification_challenge(lowered):
        return True
    if _has_non_retryable_antigravity_error(lowered):
        return False
    if any(marker in lowered for marker in _RETRYABLE_TRANSIENT_MARKERS):
        return True
    if _RETRYABLE_TRANSIENT_RE.search(lowered):
        return True
    return False


def _is_recovered_turn_result_error(
    error_message: str,
    *,
    has_substantive_final_reply: bool,
    saw_error_step: bool,
    saw_error_after_response: bool,
) -> bool:
    """Whether ``result`` carries a stale/recovered error after a completed reply.

    ``agy``'s ``steps.BuildJSONOutput`` scans the entire conversation trajectory
    via ``LastStepError`` even when ``runTurn`` succeeded and called
    ``EmitFinal("SUCCESS")``. Any earlier ``step_type=17`` retry step (such as
    ``API error (attempt 1): ... streamGenerateContent?alt=sse: EOF`` or
    ``API error (attempt 1): ... stream idle timeout``) therefore overwrites
    ``result.status`` to ``"ERROR"`` on that turn and every subsequent turn in
    the conversation.

    We suppress the false trailing error only when:
    1. The turn delivered a substantive final reply (post-tool when tools ran),
    2. ``agy`` did not mark the reply as truncated (``(response may be truncated)``),
    3. No unrecovered ``error_message`` step occurred after the final
       ``agent_response`` step, and
    4. The error is a transient ``API error (attempt N): ...`` retry notice, a
       trailing ``streamGenerateContent`` EOF after the full reply, or a
       historical trajectory error from an earlier step/turn
       (``not saw_error_step or not saw_error_after_response``) with a
       recoverable retry/stream error signature.
    """
    if not has_substantive_final_reply or not error_message:
        return False
    if error_message.endswith(_TRUNCATED_RESPONSE_SUFFIX):
        return False
    if saw_error_after_response:
        return False
    if _TRANSIENT_RETRY_ERROR_RE.match(error_message):
        return True
    if _STREAM_GENERATE_EOF_RE.search(error_message):
        return True
    return False


def _usage_counters(raw: Any) -> Optional[Dict[str, int]]:
    if not isinstance(raw, dict) or not any(key in raw for key in _USAGE_FIELDS):
        return None
    counters: Dict[str, int] = {}
    for key in _USAGE_FIELDS:
        value = raw.get(key, 0)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return None
        counters[key] = value
    return counters


def _normalize_usage(usage: Dict[str, int]) -> Optional[Dict[str, Any]]:
    # agy input_tokens excludes cache hits; Hub's shared normalizer expects
    # input to include them and subtracts cached tokens when computing total.
    # Use "cached_tokens" (not Anthropic's "cache_read_input_tokens") so the
    # pre-summed input_tokens is never re-added by provider-specific rules.
    cache_creation = usage.get("cache_creation_tokens", 0)
    raw: Dict[str, Any] = {
        "input_tokens": usage["input_tokens"] + usage["cache_read_tokens"] + cache_creation,
        "cached_tokens": usage["cache_read_tokens"],
        "output_tokens": usage["output_tokens"],
        "reasoning_tokens": usage["thinking_tokens"],
        "total_tokens": usage["total_tokens"],
    }
    if cache_creation > 0:
        raw["cache_write_tokens"] = cache_creation
    return normalize_provider_usage(raw, "antigravity")


def _actionable_headless_error(message: str) -> str:
    """Translate agy's headless permission/decode errors into Hub guidance."""
    lowered = message.lower()
    is_upstream_eof = "unexpected eof" in lowered and any(
        marker in lowered
        for marker in (
            "streamgeneratecontent",
            "request failed",
            "api error",
            "http",
            "grpc",
            "proxy",
            "connection",
        )
    )
    if (
        "headless mode cannot prompt" in lowered
        or "permission" in lowered
        or ("unexpected eof" in lowered and not is_upstream_eof)
        or "failed to decode stream input" in lowered
    ):
        return (
            f"{message} — Antigravity could not prompt for tool permission in headless Chat. "
            "Enable Solo Mode for this Chat (auto-approves tools) and retry."
        )
    return message


# Shown only after the bounded in-turn retries are exhausted. It must not
# expose credentials, email addresses, or internal host names; it tells the
# user what happened and the one action that clears a persistent challenge.
_VERIFICATION_REQUIRED_GUIDANCE = (
    "Antigravity account verification is required before it can continue. "
    "This intermittent upstream check usually clears on its own and the turn "
    "was retried automatically, but it is still being rejected. Open "
    "Antigravity in a browser, complete the account verification if prompted, "
    "and then resend your message; your conversation history is preserved."
)


def _actionable_verification_error(message: str) -> str:
    """Replace a bare/raw verification challenge with actionable guidance.

    Hub only reaches this path once in-turn recovery retries are exhausted, so
    the user gets a clear next step instead of the opaque literal
    ``"Verification Required"``. No account identifiers or credentials are
    included.
    """
    if not _is_account_verification_challenge(message):
        return message
    return _VERIFICATION_REQUIRED_GUIDANCE
