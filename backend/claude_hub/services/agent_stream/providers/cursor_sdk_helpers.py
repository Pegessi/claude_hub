"""Helper functions and schemas for the Cursor official Python SDK bridge transport."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from cursor_sdk import (
    DeleteToolApprovalRequest,
    McpToolApprovalRequest,
    ReadToolApprovalRequest,
    ShellToolApprovalRequest,
    ToolApprovalDecision,
    ToolApprovalRequest,
    ToolApproved,
    ToolRejected,
    WriteToolApprovalRequest,
)

from claude_hub.services.runtime_isolation import resolve_runtime_home

from ....models import ManagedSession
from .cursor_helpers import _cursor_config_root

HUB_ASK_USER_TOOL_NAME = "hub_ask_user"
DEFAULT_CURSOR_SDK_MODEL = "default"
_BUILT_IN_ASK_QUESTION_TOOL = "askQuestion"
_SDK_BRIDGE_STARTUP_TIMEOUT_S = 30.0
_SDK_CANCEL_CONFIRM_TIMEOUT_S = 10.0
_SDK_API_KEY_ENV_NAMES: Tuple[str, ...] = ("GROK_BUILD_API_KEY", "CURSOR_API_KEY")
_SDK_LOGIN_AUTH_FILE_ENV = "CURSOR_SDK_AUTH_FILE"
_HUB_ASK_USER_SYSTEM_PROMPT_APPEND = (
    "When you need to ask the user a structured question with selectable options, "
    "call the `hub_ask_user` tool instead of `AskQuestion`."
)
HUB_ASK_USER_INPUT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {
            "type": "string",
            "description": "Optional heading for the question card.",
        },
        "questions": {
            "type": "array",
            "description": "Questions to present to the user in Hub Chat.",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "Stable identifier for this question.",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "Question prompt shown to the user.",
                    },
                    "options": {
                        "type": "array",
                        "description": "Selectable answer choices.",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": "Option identifier returned when selected.",
                                },
                                "label": {
                                    "type": "string",
                                    "description": "Human-readable option label.",
                                },
                                "description": {
                                    "type": "string",
                                    "description": "Optional explanation for this option.",
                                },
                            },
                            "required": ["id", "label"],
                        },
                    },
                    "allow_multiple": {
                        "type": "boolean",
                        "description": "Whether the user may select multiple options.",
                    },
                    "allowMultiple": {
                        "type": "boolean",
                        "description": "Alias for allow_multiple.",
                    },
                },
                "required": ["id", "prompt", "options"],
            },
        },
    },
    "required": ["questions"],
}
_TRUTHY_SDK_VALUES = frozenset({"1", "true", "yes", "on", "sdk"})
_FALSY_SDK_VALUES = frozenset({"0", "false", "no", "off", "acp", "native"})


def cursor_sdk_transport_enabled(session: ManagedSession) -> bool:
    """Return whether ``session`` opts into the official Cursor Python SDK transport.

    Precedence:
    1. Explicit ``session.cursor_transport == "sdk"`` -> ``True``;
       explicit ``session.cursor_transport == "acp"`` -> ``False``.
    2. Session ``env`` or process ``os.environ`` overrides:
       ``CLAUDE_HUB_CURSOR_TRANSPORT``, ``CURSOR_TRANSPORT``, or
       ``CLAUDE_HUB_CURSOR_SDK_TRANSPORT``.
    3. Default: ``False`` (preserves ``CursorSession`` / ``agent acp``).
    """
    transport_attr = (getattr(session, "cursor_transport", None) or "").strip().lower()
    if transport_attr == "sdk":
        return True
    if transport_attr == "acp":
        return False
    env = getattr(session, "env", None) or {}
    for scope in (env, os.environ):
        if not isinstance(scope, Mapping):
            continue
        for key in ("CLAUDE_HUB_CURSOR_TRANSPORT", "CURSOR_TRANSPORT"):
            raw = scope.get(key)
            if isinstance(raw, str) and raw.strip():
                val = raw.strip().lower()
                if val == "sdk":
                    return True
                if val in {"acp", "native", "terminal", "terminal_transcript"}:
                    return False
        raw_flag = scope.get("CLAUDE_HUB_CURSOR_SDK_TRANSPORT")
        if isinstance(raw_flag, str) and raw_flag.strip():
            val = raw_flag.strip().lower()
            if val in _TRUTHY_SDK_VALUES:
                return True
            if val in _FALSY_SDK_VALUES:
                return False
    return False


def _read_sdk_login_api_key(session: Optional[ManagedSession] = None) -> Optional[str]:
    """Read the key persisted by the official TypeScript SDK Login flow.

    Python ``cursor-sdk`` 1.7.0 only resolves explicit keys from its
    ``GROK_BUILD_API_KEY`` / ``CURSOR_API_KEY`` environment chain; it does not
    read ``~/.cursor/sdk/auth.json`` itself. Hub performs that local-file
    fallback without logging the credential.
    """
    env = getattr(session, "env", None) or {}
    raw_path = ""
    if isinstance(env, Mapping):
        raw_path = str(env.get(_SDK_LOGIN_AUTH_FILE_ENV) or "").strip()
    if not raw_path:
        raw_path = os.environ.get(_SDK_LOGIN_AUTH_FILE_ENV, "").strip()
    auth_path = (
        Path(raw_path).expanduser() if raw_path else Path.home() / ".cursor" / "sdk" / "auth.json"
    )
    try:
        payload = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    key = payload.get("apiKey")
    if isinstance(key, str) and key.strip():
        return key.strip()
    return None


def _resolve_sdk_api_key(session: ManagedSession) -> Optional[str]:
    """Resolve the Cursor SDK key from session env, process env, or SDK Login file.

    Mirrors ``cursor_sdk._helpers._API_KEY_ENV_NAMES`` where ``GROK_BUILD_API_KEY``
    takes precedence over ``CURSOR_API_KEY``.
    """
    env = getattr(session, "env", None) or {}
    for scope in (env, os.environ):
        if not isinstance(scope, Mapping):
            continue
        for key in _SDK_API_KEY_ENV_NAMES:
            raw = scope.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return _read_sdk_login_api_key(session)


def cursor_sdk_state_root(session: Optional[ManagedSession] = None) -> Path:
    """Return the per-session isolated Cursor SDK ``state_root`` directory.

    Honors ``CURSOR_SDK_STATE_ROOT`` in ``session.env`` or ``os.environ`` when set
    (scoping under ``<override>/<session_id>/state`` when ``session`` is provided);
    otherwise defaults to ``<runtime_home>/cursor-sdk/<session_id>/state``.
    """
    session_id = (
        str(getattr(session, "id", None) or getattr(session, "tab_id", None) or "default").strip()
        if session is not None
        else "default"
    ) or "default"
    env = (getattr(session, "env", None) or {}) if session is not None else {}
    for scope in (env, os.environ):
        if isinstance(scope, Mapping):
            override = scope.get("CURSOR_SDK_STATE_ROOT")
            if isinstance(override, str) and override.strip():
                base = Path(override.strip()).expanduser()
                return base / session_id / "state" if session is not None else base
    return resolve_runtime_home() / "cursor-sdk" / session_id / "state"


def _legacy_acp_store_exists(
    session: ManagedSession,
    conversation_id: str,
    *,
    cwd: str = "",
) -> bool:
    """Return ``True`` if ``conversation_id`` belongs to a legacy ACP SQLite store."""
    if (
        not conversation_id
        or conversation_id in {".", ".."}
        or "/" in conversation_id
        or "\\" in conversation_id
        or Path(conversation_id).name != conversation_id
    ):
        return False
    env = dict(os.environ)
    if isinstance(getattr(session, "env", None), Mapping):
        env.update(session.env)
    config_root = _cursor_config_root(env, cwd or getattr(session, "workspace_path", "") or "")
    acp_db = config_root / "acp-sessions" / conversation_id / "store.db"
    try:
        return acp_db.is_file()
    except OSError:
        return False


def _coerce_raw_questions(args: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Normalize ``hub_ask_user`` tool arguments into ``CursorCliTranscriptAdapter`` shape."""
    raw_list = args.get("questions")
    if not isinstance(raw_list, list):
        return []
    coerced: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_list):
        if not isinstance(item, Mapping):
            continue
        q_dict = dict(item)
        if not q_dict.get("id"):
            q_dict["id"] = f"q_{idx + 1}"
        if "allow_multiple" not in q_dict and "allowMultiple" in q_dict:
            q_dict["allow_multiple"] = bool(q_dict.get("allowMultiple"))
        coerced.append(q_dict)
    return coerced


def _format_approval_prompt(request: ToolApprovalRequest) -> Tuple[str, str]:
    """Return ``(title, prompt_text)`` for a ``cursor_sdk.ToolApprovalRequest``."""
    if isinstance(request, ShellToolApprovalRequest) or getattr(request, "kind", None) == "shell":
        command = getattr(request, "command", "") or ""
        cwd = getattr(request, "working_directory", None)
        reason = getattr(request, "reason", None)
        parts = [
            f"Approve running shell command: `{command}`" if command else "Approve shell command?"
        ]
        if isinstance(cwd, str) and cwd.strip():
            parts.append(f"Working directory: {cwd.strip()}")
        if isinstance(reason, str) and reason.strip():
            parts.append(f"Reason: {reason.strip()}")
        return "Permission", "\n".join(parts)
    if isinstance(request, WriteToolApprovalRequest) or getattr(request, "kind", None) == "write":
        path = getattr(request, "path", "") or ""
        reason = getattr(request, "reason", None)
        parts = [f"Approve writing file: {path or '(unknown path)'}?"]
        if isinstance(reason, str) and reason.strip():
            parts.append(f"Reason: {reason.strip()}")
        return "Permission", "\n".join(parts)
    if isinstance(request, DeleteToolApprovalRequest) or getattr(request, "kind", None) == "delete":
        path = getattr(request, "path", "") or ""
        reason = getattr(request, "reason", None)
        parts = [f"Approve deleting file: {path or '(unknown path)'}?"]
        if isinstance(reason, str) and reason.strip():
            parts.append(f"Reason: {reason.strip()}")
        return "Permission", "\n".join(parts)
    if isinstance(request, ReadToolApprovalRequest) or getattr(request, "kind", None) == "read":
        path = getattr(request, "path", "") or ""
        reason = getattr(request, "reason", None)
        parts = [f"Approve reading path outside workspace: {path or '(unknown path)'}?"]
        if isinstance(reason, str) and reason.strip():
            parts.append(f"Reason: {reason.strip()}")
        return "Permission", "\n".join(parts)
    if isinstance(request, McpToolApprovalRequest) or getattr(request, "kind", None) == "mcp":
        server = getattr(request, "server_name", "") or "mcp"
        tool = getattr(request, "tool_name", "") or "tool"
        raw_args = getattr(request, "args", None)
        reason = getattr(request, "reason", None)
        parts = [f"Approve MCP tool {server}/{tool}?"]
        if isinstance(raw_args, Mapping) and raw_args:
            try:
                args_str = json.dumps(dict(raw_args), ensure_ascii=False)
            except Exception:
                args_str = str(dict(raw_args))
            if len(args_str) > 300:
                args_str = args_str[:300] + "..."
            parts.append(f"Args: {args_str}")
        if isinstance(reason, str) and reason.strip():
            parts.append(f"Reason: {reason.strip()}")
        return "Permission", "\n".join(parts)
    kind = getattr(request, "kind", None) or "unknown"
    return "Permission", f"Approve tool operation ({kind})?"


def _derive_sdk_tool_kind_and_title(
    name: str, args: Mapping[str, Any]
) -> Tuple[str, str, Dict[str, Any]]:
    """Map an SDK ``ToolCallSchema`` type/name and args into ACP ``(kind, title, rawInput)``."""
    raw_input: Dict[str, Any] = dict(args)
    low = (name or "").strip()
    low_lower = low.lower()
    if low_lower == "mcp":
        prov = str(raw_input.get("providerIdentifier") or "mcp")
        tname = str(raw_input.get("toolName") or raw_input.get("name") or "tool")
        raw_input["providerIdentifier"] = prov
        raw_input["toolName"] = tname
        return "other", f"mcp__{prov}__{tname}", raw_input
    if low_lower in {"shell", "bash", "execute", "run_terminal_cmd"}:
        cmd = raw_input.get("command")
        title = f"`{cmd}`" if isinstance(cmd, str) and cmd else "Shell"
        return "execute", title, raw_input
    if low_lower in {"read", "read_file"}:
        path = raw_input.get("path") or raw_input.get("file_path")
        if isinstance(path, str) and path:
            raw_input.setdefault("path", path)
            raw_input.setdefault("file_path", path)
        return "read", f"Read: {path}" if path else "Read", raw_input
    if low_lower in {
        "write",
        "edit",
        "str_replace",
        "strreplace",
        "edit_file",
        "write_file",
    }:
        path = raw_input.get("path") or raw_input.get("file_path")
        if isinstance(path, str) and path:
            raw_input.setdefault("path", path)
        return "edit", f"Edit: {path}" if path else "Edit", raw_input
    if low_lower in {"delete", "delete_file"}:
        path = raw_input.get("path") or raw_input.get("file_path")
        if isinstance(path, str) and path:
            raw_input.setdefault("path", path)
        return "delete", f"Delete: {path}" if path else "Delete", raw_input
    if low_lower in {"grep", "ripgrep"}:
        return "search", "Grep", raw_input
    if low_lower in {"glob", "find_by_name"}:
        return "search", "Find files", raw_input
    if low_lower in {"ls", "list_dir"}:
        return "search", "List directory", raw_input
    if low_lower in {"semsearch", "semantic_search", "codebase_search"}:
        if "query" not in raw_input and isinstance(raw_input.get("search_term"), str):
            raw_input["query"] = raw_input["search_term"]
        return "search", "SemSearch", raw_input
    if low_lower in {"readlints", "read_lints"}:
        return "other", "ReadLints", raw_input
    if low_lower in {"generateimage", "generate_image"}:
        raw_input["_toolName"] = "generateImage"
        return "other", "GenerateImage", raw_input
    if low_lower in {"websearch", "web_search"}:
        if "searchTerm" not in raw_input and isinstance(raw_input.get("query"), str):
            raw_input["searchTerm"] = raw_input["query"]
        return "fetch", "WebSearch", raw_input
    if low_lower in {"webfetch", "web_fetch"}:
        return "fetch", "WebFetch", raw_input
    if low_lower in {"task", "subagent"}:
        raw_input["_toolName"] = "task"
        return "other", "Task", raw_input
    if low_lower in {"todowrite", "update_todos", "updatetodos"}:
        raw_input["_toolName"] = "updateTodos"
        return "other", "TodoWrite", raw_input
    if low_lower in {"createplan", "create_plan"}:
        raw_input["_toolName"] = "createPlan"
        return "other", "CreatePlan", raw_input
    if low.startswith("mcp__"):
        parts = low.split("__", 2)
        if len(parts) == 3:
            raw_input.setdefault("providerIdentifier", parts[1])
            raw_input.setdefault("toolName", parts[2])
        return "other", low, raw_input
    return "other", low or "Tool", raw_input


def _is_hub_ask_user_tool_name(name: Optional[str]) -> bool:
    if not isinstance(name, str) or not name:
        return False
    stripped = name.strip()
    return (
        stripped == HUB_ASK_USER_TOOL_NAME
        or stripped.endswith(f"__{HUB_ASK_USER_TOOL_NAME}")
        or stripped.endswith(f":{HUB_ASK_USER_TOOL_NAME}")
        or stripped.endswith(f"/{HUB_ASK_USER_TOOL_NAME}")
    )


def _is_hub_ask_user_tool_call(
    name: Optional[str],
    args: Optional[Mapping[str, Any]] = None,
) -> bool:
    if _is_hub_ask_user_tool_name(name):
        return True
    if isinstance(args, Mapping):
        for key in ("toolName", "name"):
            val = args.get(key)
            if isinstance(val, str) and _is_hub_ask_user_tool_name(val):
                return True
        nested = args.get("args")
        if isinstance(nested, Mapping):
            for key in ("toolName", "name"):
                val = nested.get(key)
                if isinstance(val, str) and _is_hub_ask_user_tool_name(val):
                    return True
    return False


def _extract_mcp_content_text(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    texts: List[str] = []
    for item in content:
        if not isinstance(item, Mapping):
            continue
        text_obj = item.get("text")
        if isinstance(text_obj, Mapping) and isinstance(text_obj.get("text"), str):
            if text_obj["text"]:
                texts.append(text_obj["text"])
        elif isinstance(text_obj, str) and text_obj:
            texts.append(text_obj)
    return "\n".join(texts)


def _unwrap_sdk_tool_result(
    result: Any,
    *,
    shell_output: Optional[Mapping[str, str]] = None,
) -> Tuple[Any, bool]:
    """Unwrap ``@cursor/sdk`` ``ToolCallSchema`` ``{status, value|error}`` result envelopes.

    Returns ``(raw_output, is_failed)`` suitable for ``CursorCliTranscriptAdapter``.
    """
    if isinstance(result, Mapping) and result.get("status") in {"success", "error"}:
        if result.get("status") == "error":
            err_obj = result.get("error")
            if isinstance(err_obj, Mapping):
                msg = err_obj.get("message") or err_obj.get("error")
                payload = dict(err_obj)
                if isinstance(msg, str) and msg:
                    payload["error"] = msg
                else:
                    payload.setdefault("error", json.dumps(payload, ensure_ascii=False))
                return payload, True
            return {"error": str(err_obj or "Tool execution failed")}, True

        val = result.get("value")
        if isinstance(val, Mapping):
            unwrapped = dict(val)
            if shell_output:
                for stream_key in ("stdout", "stderr"):
                    if not unwrapped.get(stream_key) and shell_output.get(stream_key):
                        unwrapped[stream_key] = shell_output[stream_key]
            if isinstance(unwrapped.get("content"), list) and "isError" in unwrapped:
                mcp_text = _extract_mcp_content_text(unwrapped.get("content"))
                if unwrapped.get("isError") is True:
                    err_text = mcp_text or "MCP tool execution failed"
                    return {
                        "error": err_text,
                        "isError": True,
                        "content": mcp_text,
                    }, True
                if mcp_text:
                    unwrapped["content"] = mcp_text
                return unwrapped, False
            is_failed = bool(
                unwrapped.get("error")
                or unwrapped.get("isError")
                or unwrapped.get("rejected")
                or unwrapped.get("permissionDenied")
                or unwrapped.get("exitCode") not in (None, 0)
            )
            return unwrapped, is_failed
        return val, False

    if result is None:
        if shell_output and (shell_output.get("stdout") or shell_output.get("stderr")):
            return dict(shell_output), False
        return None, False

    if isinstance(result, Mapping):
        unwrapped = dict(result)
        if shell_output:
            for stream_key in ("stdout", "stderr"):
                if not unwrapped.get(stream_key) and shell_output.get(stream_key):
                    unwrapped[stream_key] = shell_output[stream_key]
        is_failed = bool(
            unwrapped.get("error")
            or unwrapped.get("isError")
            or unwrapped.get("rejected")
            or unwrapped.get("permissionDenied")
            or unwrapped.get("exitCode") not in (None, 0)
        )
        return unwrapped, is_failed

    return result, False


def _int_from_mapping(mapping: Mapping[str, Any], *keys: str) -> int:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return 0


def _normalize_sdk_usage_payload(usage: Any) -> Optional[Dict[str, Any]]:
    """Convert ``@cursor/sdk`` ``TokenUsage`` into pre-normalized Hub usage keys.

    ``@cursor/sdk`` ``TokenUsage.inputTokens`` already includes ``cacheReadTokens``
    and ``cacheWriteTokens`` (``totalTokens = inputTokens + outputTokens`` in
    ``./src/agent/usage-types.ts``). Emitting pre-normalized ``input`` / ``cached`` /
    ``cache_write`` / ``output`` / ``reasoning`` / ``total`` keys ensures
    ``normalize_provider_usage(raw, "cursor")`` takes its idempotent branch instead
    of adding cache read/write tokens a second time.
    """
    raw: Optional[Mapping[str, Any]] = None
    if usage is not None and hasattr(usage, "to_json"):
        converted = usage.to_json()
        if isinstance(converted, Mapping):
            raw = converted
    elif isinstance(usage, Mapping):
        raw = usage
    if not raw:
        return None

    input_tokens = _int_from_mapping(raw, "input", "input_tokens", "inputTokens")
    cached_tokens = _int_from_mapping(raw, "cached", "cache_read_tokens", "cacheReadTokens")
    cache_write_tokens = _int_from_mapping(
        raw, "cache_write", "cache_write_tokens", "cacheWriteTokens"
    )
    output_tokens = _int_from_mapping(raw, "output", "output_tokens", "outputTokens")
    reasoning_tokens = _int_from_mapping(raw, "reasoning", "reasoning_tokens", "reasoningTokens")
    total_tokens = _int_from_mapping(raw, "total", "total_tokens", "totalTokens")

    effective_input = (
        max(input_tokens, cached_tokens + cache_write_tokens)
        if input_tokens
        else (cached_tokens + cache_write_tokens)
    )
    effective_total = (
        max(0, effective_input - cached_tokens) + output_tokens
        if (effective_input or output_tokens)
        else total_tokens
    )
    if not any(
        (
            effective_input,
            cached_tokens,
            cache_write_tokens,
            output_tokens,
            reasoning_tokens,
            effective_total,
        )
    ):
        return None
    normalized: Dict[str, Any] = {
        "input": effective_input,
        "cached": cached_tokens,
        "output": output_tokens,
        "reasoning": reasoning_tokens,
        "total": effective_total,
    }
    if cache_write_tokens > 0:
        normalized["cache_write"] = cache_write_tokens
    return normalized


def _decision_from_permission_outcome(rpc_res: Any) -> ToolApprovalDecision:
    raw_perm_outcome = rpc_res.get("outcome") if isinstance(rpc_res, Mapping) else None
    opt_id = raw_perm_outcome.get("optionId") if isinstance(raw_perm_outcome, Mapping) else None
    if opt_id == "allow_once":
        return ToolApproved()
    if opt_id == "reject_interrupt":
        return ToolRejected(reason="Rejected and interrupted by user", interrupt=True)
    return ToolRejected(reason="Rejected by user", interrupt=False)


def _question_result_from_outcome(rpc_res: Any) -> Dict[str, Any]:
    raw_outcome = rpc_res.get("outcome") if isinstance(rpc_res, Mapping) else None
    outcome_obj: Mapping[str, Any] = raw_outcome if isinstance(raw_outcome, Mapping) else {}
    answers_val = outcome_obj.get("answers")
    raw_answers = list(answers_val) if isinstance(answers_val, list) else []
    selected_by_qid: Dict[str, List[str]] = {}
    for item in raw_answers:
        if isinstance(item, Mapping):
            qid = item.get("questionId")
            sel = item.get("selectedOptionIds")
            if isinstance(qid, str) and isinstance(sel, list):
                selected_by_qid[qid] = [str(x) for x in sel]
    return {
        "outcome": str(outcome_obj.get("outcome") or "answered"),
        "answers": raw_answers,
        "selectedOptionIds": selected_by_qid,
    }


def _session_update_chunk(session_id: str, session_update: str, text: str) -> Dict[str, Any]:
    return {
        "method": "session/update",
        "params": {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": session_update,
                "content": {"type": "text", "text": text},
            },
        },
    }
