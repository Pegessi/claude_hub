"""Helper functions for Cursor persistent ``agent acp`` sessions."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from pathlib import Path
from typing import AbstractSet, Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_ACP_PRELOAD_PATH = Path(__file__).with_name("cursor_acp_preload.cjs").resolve()


def _inject_acp_preload_env(provider_env: Dict[str, str]) -> Dict[str, str]:
    """Attach ``cursor_acp_preload.cjs`` via ``NODE_OPTIONS`` for ``agent acp``.

    Cursor CLI 2026.11.11's ``./src/acp/agent-session.ts`` omits
    ``enableAgentRetries: true`` when calling ``agentClient.run``, causing
    transient ``RetriableError: [resource_exhausted]`` and stream blips to fail
    on ``attempt=0`` instead of resuming from the latest checkpoint via
    ``resumeAction``. The preload enables checkpoint retries on the ACP
    ``runOptions`` object and immediately scrubs itself from ``NODE_OPTIONS``
    so child tool shells do not inherit it.
    """
    if not _ACP_PRELOAD_PATH.is_file():
        return provider_env
    path_str = str(_ACP_PRELOAD_PATH)
    req_flag = f'--require="{path_str}"' if " " in path_str else f"--require={path_str}"
    existing = provider_env.get("NODE_OPTIONS", "").strip()
    if req_flag in existing or path_str in existing:
        return provider_env
    merged = dict(provider_env)
    merged["NODE_OPTIONS"] = f"{existing} {req_flag}".strip() if existing else req_flag
    return merged


_CONTENT_POLICY_REFUSAL_SUBSTR = "The provider refused to serve this request based on the content"
_CONTENT_POLICY_HINT = (
    " (Cursor/upstream model content safety filter rejected this prompt or context — "
    "not a local login expiry; switch models or start a fresh session to trim context)"
)

_CURSOR_EFFORT_SUFFIXES: Tuple[str, ...] = (
    "extra-high",
    "minimal",
    "medium",
    "xhigh",
    "high",
    "none",
    "low",
    "max",
)
_CURSOR_BRACKET_RE = re.compile(r"^([^[\]]+)\[(.*)\]$")
_CURSOR_LEGACY_CLAUDE_RE = re.compile(r"^claude-(\d+)\.(\d+)-(sonnet|opus|haiku)$")
_CURSOR_SHORT_CLAUDE_RE = re.compile(r"^(sonnet|opus|haiku)-(\d+)\.(\d+)$")


def _parse_cursor_model_spec(
    raw_model: str, available_base_ids: AbstractSet[str]
) -> Tuple[Optional[str], Dict[str, str]]:
    """Resolve a ``CURSOR_MODEL`` CLI slug or bracket override against ACP's
    parameterized base model catalog.

    ``agent --list-models`` emits flat legacy slugs (e.g.
    ``example-model-high``, ``cursor-grok-4.6-high-fast``, ``gpt-5.3-codex-xhigh``,
    ``sonnet-4.6-1m-thinking-high``, ``auto``), whereas ``agent acp`` with
    ``parameterizedModelPicker=True`` splits selection into a base model ID
    (``example-model``, ``grok-4.6``, ``gpt-5.3-codex``, ``claude-sonnet-4-6``,
    ``auto-smart``) plus ``session/set_config_option`` parameter values
    (``reasoning_effort``, ``reasoning``, ``effort``, ``fast``, ``thinking``,
    ``context``, ``optimize_for``).
    """
    spec = raw_model.strip()
    if not spec or not available_base_ids:
        return None, {}

    explicit_params: Dict[str, str] = {}
    has_brackets = False
    bracket = _CURSOR_BRACKET_RE.fullmatch(spec)
    if bracket is not None:
        has_brackets = True
        spec = bracket.group(1).strip()
        inner = bracket.group(2).strip()
        if inner:
            for part in inner.split(","):
                if "=" in part:
                    key, val = part.split("=", 1)
                    key = key.strip()
                    val = val.strip()
                    if key and val:
                        explicit_params[key] = val

    if spec in available_base_ids:
        params = dict(explicit_params)
        if not has_brackets:
            # Bare composer-2 defaults to fast=true in Cursor's model catalog,
            # whereas composer-2.5 exposes a separate composer-2.5-fast pair.
            default_fast = "true" if spec == "composer-2" else "false"
            params.setdefault("_fast_default", default_fast)
            params.setdefault("_effort_default", "medium")
            params.setdefault("_thinking_default", "false")
            params.setdefault("_context_default", "default")
        return spec, params

    if spec == "auto" and "auto-smart" in available_base_ids:
        return "auto-smart", dict(explicit_params)

    rem = spec
    fast: Optional[str] = None
    thinking: Optional[str] = None
    effort: Optional[str] = None
    context: Optional[str] = None

    if rem.endswith("-fast") and rem not in available_base_ids:
        fast = "true"
        rem = rem[:-5]
    elif rem.endswith("-standard") and rem not in available_base_ids:
        fast = "false"
        rem = rem[:-9]

    if rem.endswith("-thinking") and rem not in available_base_ids:
        thinking = "true"
        rem = rem[:-9]

    if rem.endswith("-1m") and rem not in available_base_ids:
        context = "1m"
        rem = rem[:-3]

    for eff in _CURSOR_EFFORT_SUFFIXES:
        if rem.endswith(f"-{eff}") and rem not in available_base_ids:
            effort = eff
            rem = rem[: -(len(eff) + 1)]
            break

    if rem.endswith("-thinking") and rem not in available_base_ids:
        thinking = "true"
        rem = rem[:-9]

    if rem.endswith("-1m") and rem not in available_base_ids:
        context = "1m"
        rem = rem[:-3]

    candidates: List[str] = [rem]
    if rem.startswith("cursor-"):
        candidates.append(rem[len("cursor-") :])
    claude_match = _CURSOR_LEGACY_CLAUDE_RE.fullmatch(rem)
    if claude_match is not None:
        candidates.append(
            f"claude-{claude_match.group(3)}-{claude_match.group(1)}-{claude_match.group(2)}"
        )
    short_claude_match = _CURSOR_SHORT_CLAUDE_RE.fullmatch(rem)
    if short_claude_match is not None:
        candidates.append(
            f"claude-{short_claude_match.group(1)}-{short_claude_match.group(2)}-{short_claude_match.group(3)}"
        )

    base_id = next((cand for cand in candidates if cand in available_base_ids), None)
    if base_id is None:
        return None, {}

    params = dict(explicit_params)
    if fast is not None:
        params.setdefault("fast", fast)
    elif not has_brackets:
        default_fast = "true" if base_id == "composer-2" else "false"
        params.setdefault("_fast_default", default_fast)
    if thinking is not None:
        params.setdefault("thinking", thinking)
    elif not has_brackets and (
        effort is not None or claude_match is not None or short_claude_match is not None
    ):
        params.setdefault("_thinking_default", "false")
    if context is not None:
        params.setdefault("context", context)
    elif not has_brackets:
        params.setdefault("_context_default", "default")
    if effort is not None:
        params.setdefault("_effort", effort)
    elif not has_brackets:
        params.setdefault("_effort_default", "medium")
    return base_id, params


def _resolve_config_option_updates(
    params: Mapping[str, str], config_options: Sequence[Dict[str, Any]]
) -> List[Tuple[str, str]]:
    """Determine ``(configId, value)`` updates needed to satisfy ``params``."""
    by_id: Dict[str, Dict[str, Any]] = {
        opt["id"]: opt
        for opt in config_options
        if isinstance(opt, dict) and isinstance(opt.get("id"), str)
    }
    updates: List[Tuple[str, str]] = []

    def _valid_values(opt: Dict[str, Any]) -> set[str]:
        raw_opts = opt.get("options")
        if not isinstance(raw_opts, list):
            return set()
        return {
            item["value"]
            for item in raw_opts
            if isinstance(item, dict) and isinstance(item.get("value"), str)
        }

    for key, val in params.items():
        if key.startswith("_") or key in ("model", "mode"):
            continue
        opt = by_id.get(key)
        if opt is None:
            continue
        if val in _valid_values(opt) and opt.get("currentValue") != val:
            updates.append((key, val))

    effort = params.get("_effort") or params.get("_effort_default")
    if effort:
        for eff_key in ("reasoning_effort", "reasoning", "effort"):
            if eff_key in params:
                break
            opt = by_id.get(eff_key)
            if opt is None:
                continue
            valid = _valid_values(opt)
            target: Optional[str] = None
            if effort in valid:
                target = effort
            elif effort in ("xhigh", "extra-high"):
                for alias in ("xhigh", "extra-high", "max"):
                    if alias in valid:
                        target = alias
                        break
            elif effort == "max":
                for alias in ("max", "xhigh", "extra-high"):
                    if alias in valid:
                        target = alias
                        break
            if target is not None and opt.get("currentValue") != target:
                updates.append((eff_key, target))
            break

    if "thinking" not in params and "_thinking_default" in params:
        opt = by_id.get("thinking")
        if opt is not None:
            target = params["_thinking_default"]
            if target in _valid_values(opt) and opt.get("currentValue") != target:
                updates.append(("thinking", target))

    if "fast" not in params and "_fast_default" in params:
        opt = by_id.get("fast")
        if opt is not None:
            target = params["_fast_default"]
            if target in _valid_values(opt) and opt.get("currentValue") != target:
                updates.append(("fast", target))

    if "context" not in params and "_context_default" in params:
        opt = by_id.get("context")
        if opt is not None:
            target = params["_context_default"]
            if target in _valid_values(opt) and opt.get("currentValue") != target:
                updates.append(("context", target))

    return updates


def _cursor_config_root(env: Dict[str, str], cwd: str) -> Path:
    """Resolve Cursor's config directory matching ``cursor-config/dist/paths.js``."""
    from ..._cursor_verify import resolve_cursor_roots

    _, acp_root = resolve_cursor_roots(env=env, cwd=cwd)
    return acp_root


def _ensure_acp_meta_file(target_dir: Path, cwd: str) -> None:
    meta_path = target_dir / "meta.json"
    if meta_path.is_symlink():
        raise OSError("refusing to write symlinked meta.json")
    if meta_path.exists():
        return
    real_cwd = os.path.realpath(cwd)
    tmp_meta = target_dir / f"meta.json.tmp-{uuid.uuid4().hex}"
    try:
        tmp_meta.write_text(
            json.dumps({"schemaVersion": 1, "cwd": real_cwd}),
            encoding="utf-8",
        )
        tmp_meta.replace(meta_path)
    finally:
        tmp_meta.unlink(missing_ok=True)


def _migrate_legacy_cli_store_for_acp(sid: str, cwd: str, env: Dict[str, str]) -> bool:
    """Copy a verified legacy ``~/.cursor/chats/<md5(cwd)>/.../store.db`` into
    ``<config_root>/acp-sessions/<sid>/`` when upgrading an existing Chat tab.

    ``agent --print --resume <sid>`` and ``agent acp`` share the exact same
    SQLite blob-store format (``store.db`` + ``meta.json``), differing only in
    their parent directory.  Never follows symlinks or overwrites an existing
    ACP store, and uses SQLite online backup so uncheckpointed ``-wal`` frames
    are preserved atomically.
    """
    if not sid or not cwd or "/" in sid or "\\" in sid or sid in {".", ".."}:
        return False
    from ..._cursor_verify import (
        _cwd_hash,
        _expand_with_home,
        _read_agent_id_from_db,
        resolve_cursor_roots,
    )

    chats_root, config_root = resolve_cursor_roots(env=env, cwd=cwd)
    acp_sessions = config_root / "acp-sessions"
    target_dir = acp_sessions / sid
    target_db = target_dir / "store.db"
    try:
        if (
            config_root.is_symlink()
            or acp_sessions.is_symlink()
            or target_dir.is_symlink()
            or target_db.is_symlink()
        ):
            return False
        if target_db.exists():
            if (
                not target_db.is_file()
                or target_db.resolve().parent.parent != acp_sessions.resolve()
            ):
                return False
            _ensure_acp_meta_file(target_dir, cwd)
            return True
    except OSError:
        return False

    raw_home = env.get("HOME")
    effective_home = Path(raw_home).expanduser() if raw_home else Path.home()
    data_dir = env.get("CURSOR_DATA_DIR")
    if isinstance(data_dir, str) and data_dir.strip():
        try:
            resolved_data = _expand_with_home(data_dir, effective_home, cwd)
            if resolved_data.resolve() != chats_root.resolve():
                return False
        except OSError:
            return False

    bucket = chats_root / "chats" / _cwd_hash(cwd)
    tmp_db: Optional[Path] = None
    try:
        if not bucket.is_dir() or bucket.is_symlink():
            return False
        matched_db: Optional[Path] = None
        for index, chat_dir in enumerate(bucket.iterdir()):
            if index >= 1000:
                return False
            db = chat_dir / "store.db"
            if chat_dir.is_symlink() or db.is_symlink() or not db.is_file():
                continue
            if db.resolve().parent.parent != bucket.resolve():
                continue
            if _read_agent_id_from_db(db) == sid:
                if matched_db is not None:
                    # Ambiguous duplicate stores — fail closed.
                    return False
                matched_db = db
        if matched_db is None:
            return False
        acp_sessions.mkdir(parents=True, exist_ok=True)
        if acp_sessions.is_symlink() or target_dir.is_symlink():
            return False
        target_dir.mkdir(exist_ok=True)
        if target_dir.is_symlink() or target_dir.resolve().parent != acp_sessions.resolve():
            return False
        tmp_db = target_dir / f"store.db.migrate-tmp-{uuid.uuid4().hex}"
        src_uri = matched_db.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(src_uri, uri=True) as src_conn:
            with sqlite3.connect(str(tmp_db)) as dst_conn:
                src_conn.backup(dst_conn)
        if target_db.is_symlink():
            return False
        tmp_db.replace(target_db)
        _ensure_acp_meta_file(target_dir, cwd)
        return True
    except (OSError, sqlite3.Error):
        return False
    finally:
        if tmp_db is not None:
            try:
                tmp_db.unlink(missing_ok=True)
            except OSError:
                pass


def _format_acp_error_text(text: str) -> str:
    cleaned = text.strip()
    if _CONTENT_POLICY_REFUSAL_SUBSTR in cleaned and _CONTENT_POLICY_HINT not in cleaned:
        return f"{cleaned}{_CONTENT_POLICY_HINT}"
    return cleaned


def _cursor_inline_error(update: Dict[str, Any]) -> Optional[str]:
    if update.get("sessionUpdate") != "agent_message_chunk":
        return None
    content = update.get("content")
    text = content.get("text") if isinstance(content, dict) else None
    if not isinstance(text, str):
        return None
    if text.startswith("\n\nError:"):
        return text.lstrip("\n").removeprefix("Error: ")
    if text in {
        "\n\nPlease sign in to continue",
        "\n\nUpgrade your plan to continue",
        "\n\nAdd a payment method to continue",
        "\n\nCheck your settings to continue",
    }:
        return text.strip()
    return None


def _cursor_runtime_record(
    params: Dict[str, Any], redact: Callable[[str], str]
) -> Optional[Dict[str, Any]]:
    """Normalize the preload's bounded diagnostics, never raw errors/headers."""
    if params.get("event") == "recovered":
        return {"type": "acp_recovered"}
    if params.get("event") == "connection":
        state = params.get("state")
        if state not in {"reconnecting", "connected"}:
            return None
        text = "Cursor connection restored" if state == "connected" else "Cursor reconnecting"
        attempt = params.get("attempt")
        if type(attempt) is int and 0 < attempt <= 100:
            text += f" (attempt {attempt})"
        return {"type": "acp_status", "state": state, "text": text}
    if params.get("event") != "error" or params.get("kind") == "CancelledError":
        return None
    message = params.get("message")
    if not isinstance(message, str) or not message.strip():
        message = "Cursor request failed"
    fields = []
    for key in (
        "kind",
        "action",
        "connectCode",
        "errorCode",
        "inferenceRequestErrorType",
        "requestId",
    ):
        value = params.get(key)
        if type(value) is int or (
            isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,160}", value)
        ):
            fields.append(f"{key}={value}")
    detail = _format_acp_error_text(redact(message[:1500]))
    if fields:
        detail += " [" + redact(", ".join(fields)) + "]"
    return {
        "type": "acp_error",
        "message": detail,
        "restart_before_send": params.get("kind") == "RetriableError"
        or params.get("action") == "login",
    }


def _build_pending_question_actions(
    answers: List[Dict[str, Any]],
    expected_call_id: Optional[str],
    pending_permissions: Dict[Any, Dict[str, Any]],
    pending_questions: Dict[Any, Dict[str, Any]],
) -> List[Tuple[Any, Dict[str, Any], Dict[str, Any]]]:
    selected_by_qid: Dict[str, List[str]] = {}
    for entry in answers:
        if not isinstance(entry, dict):
            continue
        qid = entry.get("questionId")
        sel = entry.get("selected")
        if isinstance(qid, str) and isinstance(sel, list):
            selected_by_qid[qid] = [v for v in sel if isinstance(v, str)]

    actions: List[Tuple[Any, Dict[str, Any], Dict[str, Any]]] = []
    for req_id, perm in list(pending_permissions.items()):
        question_id = perm["question_id"]
        if expected_call_id is not None and question_id != expected_call_id:
            continue
        if answers and question_id not in selected_by_qid:
            continue
        pending_permissions.pop(req_id, None)
        vals = selected_by_qid.get(question_id, [])
        choices = perm["choices"]
        option_kinds = perm.get("option_kinds") or {}
        chosen_id = choices.get(vals[0]) if len(vals) == 1 else None
        if chosen_id:
            rpc_res: Dict[str, Any] = {"outcome": {"outcome": "selected", "optionId": chosen_id}}
            is_rejected = chosen_id.startswith("reject") or option_kinds.get(
                chosen_id, ""
            ).startswith("reject")
        else:
            rpc_res = {"outcome": {"outcome": "cancelled"}}
            is_rejected = True
        synth_result: Dict[str, Any] = {"rejected": True, **rpc_res} if is_rejected else rpc_res
        actions.append(
            (
                req_id,
                rpc_res,
                {
                    "type": "tool_call",
                    "subtype": "completed",
                    "call_id": question_id,
                    "tool_call": {"askQuestionToolCall": {"args": {}, "result": synth_result}},
                },
            )
        )

    for req_id, params in list(pending_questions.items()):
        call_id = str(params.get("toolCallId") or f"ask_{req_id}")
        if expected_call_id is not None and call_id != expected_call_id:
            continue
        normalized = params.get("_normalized") or []
        qids = {q["id"] for q in normalized if isinstance(q, dict) and "id" in q}
        if answers and (not qids or not qids <= selected_by_qid.keys()):
            continue
        pending_questions.pop(req_id, None)
        if not answers:
            rpc_res = {"outcome": {"outcome": "skipped", "reason": "Questions skipped by user"}}
            synth_q_res: Dict[str, Any] = {"rejected": "Questions skipped by user"}
        else:
            acp_answers: List[Dict[str, Any]] = []
            for q in normalized:
                qid = q["id"]
                raw_selected = selected_by_qid.get(qid, [])
                label_to_id = {
                    opt["label"]: opt["id"]
                    for opt in q.get("options", [])
                    if isinstance(opt, dict) and "id" in opt and "label" in opt
                }
                valid_ids = {
                    opt["id"]
                    for opt in q.get("options", [])
                    if isinstance(opt, dict) and "id" in opt
                }
                mapped_ids = [
                    val if val in valid_ids else label_to_id.get(val, val) for val in raw_selected
                ]
                acp_answers.append({"questionId": qid, "selectedOptionIds": mapped_ids})
            rpc_res = {"outcome": {"outcome": "answered", "answers": acp_answers}}
            synth_q_res = {"success": True}
        actions.append(
            (
                req_id,
                rpc_res,
                {
                    "type": "tool_call",
                    "subtype": "completed",
                    "call_id": call_id,
                    "tool_call": {"askQuestionToolCall": {"args": {}, "result": synth_q_res}},
                },
            )
        )
    return actions


def _extract_permission_detail(tool_call: Dict[str, Any]) -> str:
    content = tool_call.get("content")
    if not isinstance(content, list):
        return ""
    parts: List[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "content":
            inner = item.get("content")
            if isinstance(inner, dict) and isinstance(inner.get("text"), str):
                text = inner["text"].strip()
                if text:
                    parts.append(text)
        elif itype == "diff":
            path = item.get("path")
            if isinstance(path, str) and path.strip():
                parts.append(f"Path: {path.strip()}")
    return "\n".join(parts)


def _is_empty_acp_shell(sid: str, cwd: str, env: Dict[str, str]) -> bool:
    """Recognize only a readable ACP metadata shell with no possible legacy store."""
    from ..._cursor_verify import _cwd_hash, _read_agent_id_from_db, resolve_cursor_roots

    if not sid or sid in {".", ".."} or "/" in sid or "\\" in sid:
        return False
    try:
        chats, config = resolve_cursor_roots(env=env, cwd=cwd)
        # Unknown legacy data roots cannot safely prove absence.
        if env.get("CURSOR_DATA_DIR"):
            from ..._cursor_verify import _expand_with_home

            home = Path(env.get("HOME") or str(Path.home())).expanduser()
            if _expand_with_home(env["CURSOR_DATA_DIR"], home, cwd).resolve() != chats.resolve():
                return False
        directory = config / "acp-sessions" / sid
        meta = directory / "meta.json"
        db = directory / "store.db"
        if any(path.is_symlink() for path in (config, directory.parent, directory, meta, db)):
            return False
        if db.exists() or not meta.is_file():
            return False
        metadata = json.loads(meta.read_text(encoding="utf-8"))
        if not isinstance(metadata, dict) or not isinstance(metadata.get("cwd"), str):
            return False
        if not metadata["cwd"] or os.path.realpath(metadata["cwd"]) != os.path.realpath(cwd):
            return False
        bucket = chats / "chats" / _cwd_hash(cwd)
        if any(path.is_symlink() for path in (chats, chats / "chats", bucket)):
            return False
        if bucket.exists():
            if not bucket.is_dir():
                return False
            for index, entry in enumerate(bucket.iterdir()):
                if index >= 1000 or entry.is_symlink() or not entry.is_dir():
                    return False
                candidate = entry / "store.db"
                if candidate.is_symlink():
                    return False
                if candidate.exists():
                    if not candidate.is_file():
                        return False
                    agent_id = _read_agent_id_from_db(candidate)
                    if not agent_id or agent_id == sid:
                        return False
        return True
    except (OSError, ValueError, TypeError):
        return False


async def _has_no_prior_turns(session: Any, pending_turn_id: Optional[str]) -> bool:
    """Exclude only the current, provably unsubmitted turn from durable history."""
    import asyncio

    from ....models import AgentStreamEventType
    from ..store import AgentStreamStore

    try:
        store = AgentStreamStore(session.workspace_id, session.id)
        count = await store.count_turns(strict=True)
        if count > 1 or (count == 1 and not pending_turn_id):
            return False
        events = await asyncio.to_thread(lambda: list(store.iter_events()))
        starts = 0
        for event in events:
            if event.type == AgentStreamEventType.TURN_STARTED and event.turn_id == pending_turn_id:
                starts += 1
            elif event.type not in (AgentStreamEventType.STATUS, AgentStreamEventType.ERROR):
                return False
            elif event.turn_id is not None:
                return False
        return starts == count
    except Exception:
        return False


async def _recover_seed_history_from_store(
    session: Any,
    pending_turn_id: Optional[str],
    *,
    existing_seed: Optional[str] = None,
) -> Optional[str]:
    """Build a conversation history seed from durable store events when ACP
    ``session/load`` falls back to ``session/new``."""
    import asyncio

    from ..fork_seed import build_seed_body
    from ..store import AgentStreamStore

    try:
        store = AgentStreamStore(session.workspace_id, session.id)
        events = await asyncio.to_thread(lambda: list(store.iter_events()))
        if pending_turn_id:
            events = [ev for ev in events if ev.turn_id != pending_turn_id]
        body = build_seed_body(events)
        if existing_seed and body:
            return f"{existing_seed}\n\n{body}"
        return body or existing_seed
    except Exception:
        return existing_seed


def _is_recovered_acp_update(update: Dict[str, Any]) -> bool:
    """Recognize substantive parent output after a transient transport error."""
    kind = update.get("sessionUpdate")
    if kind in ("tool_call", "tool_call_update"):
        return True
    if kind in ("agent_thought_chunk", "agent_message_chunk"):
        content = update.get("content")
        return isinstance(content, dict) and bool(content.get("text"))
    return False


def _count_conversation_state_turns(buf: bytes) -> int:
    """Count field-8 (``turns``) 32-byte entries in a Cursor ConversationStateStructure proto."""
    pos = 0
    turns = 0
    length = len(buf)
    while pos < length:
        tag = 0
        shift = 0
        while True:
            if pos >= length:
                return turns
            b = buf[pos]
            pos += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        field_num = tag >> 3
        wire_type = tag & 7
        if wire_type == 0:
            while pos < length and (buf[pos] & 0x80):
                pos += 1
            pos += 1
        elif wire_type == 1:
            pos += 8
        elif wire_type == 2:
            ln = 0
            shift = 0
            while True:
                if pos >= length:
                    return turns
                b = buf[pos]
                pos += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            if pos + ln > length:
                return turns
            if field_num == 8 and ln == 32:
                turns += 1
            pos += ln
        elif wire_type == 5:
            pos += 4
        else:
            break
    return turns


def _read_acp_committed_turn_count(sid: Optional[str], cwd: str, env: Dict[str, str]) -> int:
    """Return the number of committed turns in ``<config_root>/acp-sessions/<sid>/store.db``.

    Cursor's ``AgentStore.handleCheckpoint`` writes the serialized
    ``ConversationStateStructure`` into ``blobs`` and updates
    ``meta.latestRootBlobId`` before updating ``this.conversationStateStructure``
    in memory. Field 8 (``turns``) of ``ConversationStateStructure`` holds one
    32-byte SHA-256 entry per turn that has reached at least one post-step
    checkpoint. When a turn is cancelled via ``session/cancel`` before its
    first post-step checkpoint arrives, ``turns`` count remains unchanged and
    the cancelled turn's user message and tool calls are absent from
    ``this.agentStore.getConversationStateStructure()``.
    """
    if not sid or "/" in sid or "\\" in sid or sid in {".", ".."}:
        return 0
    try:
        config_root = _cursor_config_root(env, cwd)
        db_path = config_root / "acp-sessions" / sid / "store.db"
        if not db_path.is_file() or db_path.is_symlink():
            return 0
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = '0'").fetchone()
            if not row or not row[0]:
                return 0
            raw_val = row[0]
            text_val = bytes.fromhex(raw_val).decode("utf-8") if isinstance(raw_val, str) else ""
            meta = json.loads(text_val) if text_val else {}
            root_id = meta.get("latestRootBlobId")
            if not isinstance(root_id, str) or not root_id:
                return 0
            blob_row = conn.execute("SELECT data FROM blobs WHERE id = ?", (root_id,)).fetchone()
            if not blob_row or not isinstance(blob_row[0], (bytes, bytearray)):
                return 0
            return _count_conversation_state_turns(bytes(blob_row[0]))
    except Exception:
        return 0
