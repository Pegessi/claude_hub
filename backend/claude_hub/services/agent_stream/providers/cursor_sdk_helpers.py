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
_BUILT_IN_ASK_QUESTION_TOOL = "askQuestion"
_SDK_BRIDGE_STARTUP_TIMEOUT_S = 30.0
_SDK_CANCEL_CONFIRM_TIMEOUT_S = 10.0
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


def cursor_sdk_state_root(session: Optional[ManagedSession] = None) -> Path:
    """Return the isolated Cursor SDK ``state_root`` directory under Hub runtime home.
    Honors ``CURSOR_SDK_STATE_ROOT`` in ``session.env`` or ``os.environ`` when set;
    otherwise defaults to ``<runtime_home>/cursor_sdk_state``.
    """
    env = (getattr(session, "env", None) or {}) if session is not None else {}
    for scope in (env, os.environ):
        if isinstance(scope, Mapping):
            override = scope.get("CURSOR_SDK_STATE_ROOT")
            if isinstance(override, str) and override.strip():
                return Path(override.strip()).expanduser()
    return resolve_runtime_home() / "cursor_sdk_state"


def _legacy_acp_store_exists(
    session: ManagedSession,
    conversation_id: str,
    *,
    cwd: str = "",
) -> bool:
    """Return True if ``conversation_id`` already exists as a legacy ACP SQLite store.
    Legacy ``agent acp`` sessions persist state in
    ``<cursor_config_root>/acp-sessions/<sid>/store.db``. The SDK bridge uses
    its own ``state_root`` store and must not reinterpret a legacy ACP session
    ID as an SDK agent ID.
    """
    if not conversation_id or "/" in conversation_id or "\\" in conversation_id:
        return False
    env = dict(getattr(session, "env", None) or {})
    effective_cwd = cwd or getattr(session, "workspace_path", None) or os.getcwd()
    try:
        cfg_root = _cursor_config_root(env, effective_cwd)
        legacy_db = cfg_root / "acp-sessions" / conversation_id / "store.db"
        return legacy_db.is_file()
    except OSError:
        return False


def _coerce_raw_questions(args: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Extract raw questions list from ``hub_ask_user`` arguments."""
    raw_questions = args.get("questions")
    if isinstance(raw_questions, list):
        return [dict(q) for q in raw_questions if isinstance(q, Mapping)]
    # Support single-question top-level shorthand if a model omits the outer array.
    if isinstance(args.get("prompt"), str) and isinstance(args.get("options"), list):
        return [
            {
                "id": str(args.get("id") or args.get("question_id") or "q1"),
                "prompt": args["prompt"],
                "options": list(args["options"]),
                "allow_multiple": bool(
                    args.get("allow_multiple") or args.get("allowMultiple") or False
                ),
            }
        ]
    return []


def _format_approval_prompt(request: ToolApprovalRequest) -> Tuple[str, str]:
    """Return ``(title, prompt_label)`` for an SDK :class:`ToolApprovalRequest`."""
    if isinstance(request, ShellToolApprovalRequest) or getattr(request, "kind", None) == "shell":
        cmd = getattr(request, "command", "") or ""
        cwd = getattr(request, "working_directory", "") or ""
        reason = getattr(request, "reason", None)
        parts = ["Approve shell command?"]
        if cmd:
            parts.append(f"Command: {cmd}")
        if cwd:
            parts.append(f"Directory: {cwd}")
        if isinstance(reason, str) and reason.strip():
            parts.append(f"Reason: {reason.strip()}")
        return "Permission", "\n".join(parts)
    if isinstance(request, WriteToolApprovalRequest) or getattr(request, "kind", None) == "write":
        path = getattr(request, "path", "") or ""
        is_new = bool(getattr(request, "is_new_file", False))
        diff = getattr(request, "diff", "") or ""
        reason = getattr(request, "reason", None)
        action = "create file" if is_new else "write file"
        parts = [f"Approve {action}: {path or '(unknown path)'}?"]
        if isinstance(reason, str) and reason.strip():
            parts.append(f"Reason: {reason.strip()}")
        if isinstance(diff, str) and diff.strip():
            snippet = diff.strip()
            if len(snippet) > 400:
                snippet = snippet[:400] + "\n..."
            parts.append(f"Diff:\n{snippet}")
        return "Permission", "\n".join(parts)
    if isinstance(request, DeleteToolApprovalRequest) or getattr(request, "kind", None) == "delete":
        path = getattr(request, "path", "") or ""
        return "Permission", f"Approve deleting file: {path or '(unknown path)'}?"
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
    """Map an SDK tool name and args into ACP ``(kind, title, rawInput)``."""
    raw_input: Dict[str, Any] = dict(args)
    low = (name or "").strip()
    low_lower = low.lower()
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
    if low_lower in {"write", "edit", "str_replace", "strreplace", "edit_file", "write_file"}:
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
