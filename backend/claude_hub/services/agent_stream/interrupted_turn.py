"""Context continuation for interrupted/steered Chat turns.

When a user interrupts an active turn (via Steer fallback cancel+resend or
manual Stop followed by a new message) and the underlying provider did not
persist the interrupted turn in its conversation history (for example, Cursor
ACP cancelling before a post-step checkpoint commits to ``store.db``, Claude
CLI terminated before ``system/init`` / user JSONL write, Codex interrupted
before ``turn/start``, or MASO aborted before ``message_injected``), Hub wraps
the unpersisted turn's user request, completed tool summaries, and partial
assistant draft in a sentinel block prepended to the next provider prompt.

Frontend-visible ``turn_started.summary`` (``visible_text``) and transcript
backfill/fork paths strip the sentinel block so UI bubbles stay clean.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from ...models import AgentStreamEvent, AgentStreamEventType
from .fork_seed import strip_fork_seed_history
from .native import (
    strip_hub_runtime_guidance,
    strip_image_attachment_guidance,
    strip_question_protocol_guidance,
)

_INTERRUPTED_TURN_START = "<<<INTERRUPTED_TURN_CONTEXT_V1>>>"
_INTERRUPTED_TURN_END = "<<<END_INTERRUPTED_TURN_CONTEXT_V1>>>"

_MAX_INTERRUPTED_TURNS = 5
_MAX_TOOL_SUMMARIES_PER_TURN = 8
_MAX_TOOL_TARGET_CHARS = 120
_MAX_TOOL_RESULT_PREVIEW_CHARS = 140
_MAX_ASSISTANT_DRAFT_CHARS = 500


@dataclass(frozen=True)
class InterruptedToolSummary:
    """Compact summary of a tool call that completed before turn interruption."""

    call_id: str
    name: str
    target: str = ""
    status: str = "completed"
    result_preview: str = ""

    def format_line(self) -> str:
        header = f"`{self.name}`"
        if self.target:
            header = f"{header} (`{self.target}`)"
        line = f"- {header} [{self.status}]"
        if self.result_preview:
            line = f"{line}: {self.result_preview}"
        return line


@dataclass
class InterruptedTurnContext:
    """Captured state of an interrupted turn that was not retained by the provider."""

    turn_id: Optional[str]
    user_text: str
    visible_text: str = ""
    images: List[bytes] = field(default_factory=list)
    attachment_ids: List[str] = field(default_factory=list)
    image_count: int = 0
    tool_summaries: List[InterruptedToolSummary] = field(default_factory=list)
    assistant_draft: str = ""
    provider_message_uuid: Optional[str] = None

    @property
    def effective_image_count(self) -> int:
        return max(self.image_count, len(self.images))

    def has_content(self) -> bool:
        return bool(
            self.user_text.strip()
            or self.visible_text.strip()
            or self.effective_image_count > 0
            or self.tool_summaries
            or self.assistant_draft.strip()
        )

    def is_subsumed_by(self, next_text: str) -> bool:
        """Return True if ``next_text`` already embeds this turn's user message
        (for example, Feishu Bot's ``[上一条]`` batch merge) and no images or
        completed tools need separate carry-over."""
        if self.effective_image_count > 0 or self.tool_summaries:
            return False
        if not isinstance(next_text, str) or not next_text.strip():
            return False
        vis = self.visible_text.strip()
        usr = self.user_text.strip()
        if vis and vis in next_text:
            return True
        if usr and usr in next_text:
            return True
        return False


def _clean_single_line(value: str, max_chars: int) -> str:
    collapsed = " ".join(value.split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 1].rstrip() + "…"


def _extract_tool_target(args: Dict[str, Any]) -> str:
    if not isinstance(args, dict):
        return ""
    for key in (
        "file_path",
        "path",
        "command",
        "cmd",
        "pattern",
        "query",
        "url",
        "subagent_name",
        "description",
        "skill",
    ):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return _clean_single_line(val.strip(), _MAX_TOOL_TARGET_CHARS)
    return ""


def _extract_result_preview(name: str, status: str, result: Any) -> str:
    if result is None:
        return ""
    # Avoid bloating the continuation prompt with full file reads on success;
    # the file path in target is sufficient for the model to know what was read.
    lower_name = name.strip().lower()
    if lower_name in {"read", "read_file"} and status == "completed":
        return ""
    raw_text = ""
    if isinstance(result, str):
        raw_text = result.strip()
    elif isinstance(result, dict):
        for key in ("error", "output", "stdout", "stderr", "content", "message"):
            candidate = result.get(key)
            if isinstance(candidate, str) and candidate.strip():
                raw_text = candidate.strip()
                break
    if not raw_text:
        return ""
    # Only include short previews or error messages.
    if status != "failed" and len(raw_text) > 280:
        return ""
    return _clean_single_line(raw_text, _MAX_TOOL_RESULT_PREVIEW_CHARS)


def summarize_tool_call(
    call_id: str,
    name: str,
    args: Optional[Dict[str, Any]],
    status: str = "completed",
    result: Any = None,
) -> InterruptedToolSummary:
    clean_name = name.strip() if isinstance(name, str) and name.strip() else "Tool"
    clean_status = status.strip() if isinstance(status, str) and status.strip() else "completed"
    safe_args = args if isinstance(args, dict) else {}
    target = _extract_tool_target(safe_args)
    preview = _extract_result_preview(clean_name, clean_status, result)
    return InterruptedToolSummary(
        call_id=call_id,
        name=clean_name,
        target=target,
        status=clean_status,
        result_preview=preview,
    )


def clean_user_prompt_text(text: str) -> str:
    """Strip internal sentinel blocks so only the user/channel prompt remains."""
    if not isinstance(text, str) or not text:
        return ""
    cleaned = strip_question_protocol_guidance(text)
    cleaned = strip_image_attachment_guidance(cleaned)
    cleaned = strip_hub_runtime_guidance(cleaned)
    cleaned = strip_fork_seed_history(cleaned)
    cleaned = strip_interrupted_turn_context(cleaned)
    return cleaned.strip()


def format_interrupted_turn_context(
    turns: Sequence[InterruptedTurnContext],
    new_text: str,
) -> str:
    """Prepend unpersisted interrupted turn context ahead of ``new_text``.

    The injected block is wrapped in ``<<<INTERRUPTED_TURN_CONTEXT_V1>>>`` ...
    ``<<<END_INTERRUPTED_TURN_CONTEXT_V1>>>`` so ``strip_interrupted_turn_context``
    can recover ``new_text`` losslessly.
    """
    valid_turns = [t for t in turns if t.has_content()][-_MAX_INTERRUPTED_TURNS:]
    if not valid_turns:
        return new_text

    lines: List[str] = [
        _INTERRUPTED_TURN_START,
        (
            "The user sent a follow-up or correction while you were still processing "
            "their previous request, interrupting the earlier turn before it was saved "
            "to provider history. Treat the interrupted request(s) below and the new "
            "message that follows this block as one continuous intent, and respond "
            "directly without mentioning session recovery or missing context."
        ),
        (
            "用户在你处理上一条消息中途发来了补充或修正说明，上一轮执行已中断（底层会话未保存该轮记录）。"
            "请将下方「前一条被你新消息打断的原始请求」与紧随本块之后的「刚刚补充/修正的最新指令」"
            "视为同一连续意图一并处理，自然衔接上下文并直接作答，切勿声称“当前是新建会话/没收到前一条消息”"
            "或复述本提示。"
        ),
    ]

    total = len(valid_turns)
    for idx, item in enumerate(valid_turns, start=1):
        img_count = item.effective_image_count
        img_note = ""
        if img_count > 0:
            img_note = f"（附带 {img_count} 张图片，已随本轮消息一并附上）"
        if total == 1:
            header = f"[前一条被你新消息打断的原始请求{img_note}]"
        else:
            header = f"[前序被中断的原始请求 #{idx}{img_note}]"
        lines.append("")
        lines.append(header)
        user_body = item.user_text.strip()
        if user_body:
            lines.append(user_body)
        elif img_count > 0:
            lines.append("（用户仅发送了图片附件）")

        if item.tool_summaries:
            lines.append("")
            lines.append("[中断前已完成的工具调用]")
            for summary in item.tool_summaries[:_MAX_TOOL_SUMMARIES_PER_TURN]:
                lines.append(summary.format_line())

        draft = item.assistant_draft.strip()
        if draft:
            if len(draft) > _MAX_ASSISTANT_DRAFT_CHARS:
                draft = draft[: _MAX_ASSISTANT_DRAFT_CHARS - 1].rstrip() + "…"
            lines.append("")
            lines.append("[中断前已输出的部分回复草稿]")
            lines.append(draft)

    lines.append("")
    lines.append("[刚刚补充/修正的最新指令（紧随本块之后）]")
    lines.append(_INTERRUPTED_TURN_END)
    prefix = "\n".join(lines)
    if new_text:
        return f"{prefix}\n\n{new_text}"
    return prefix


def strip_interrupted_turn_context(text: str) -> str:
    """Remove ``<<<INTERRUPTED_TURN_CONTEXT_V1>>>`` blocks from ``text``."""
    if not isinstance(text, str) or _INTERRUPTED_TURN_START not in text:
        return text
    out = text
    while True:
        start = out.find(_INTERRUPTED_TURN_START)
        if start == -1:
            break
        end = out.find(_INTERRUPTED_TURN_END, start)
        if end == -1:
            break
        after = end + len(_INTERRUPTED_TURN_END)
        while after < len(out) and out[after] in ("\r", "\n"):
            after += 1
        out = out[:start] + out[after:]
    return out


def is_background_turn_metadata(turn_id: Optional[str], metadata: Optional[Dict[str, Any]]) -> bool:
    """Return True if the turn belongs to a background/scheduled/patrol task."""
    meta = metadata if isinstance(metadata, dict) else {}
    if bool(meta.get("yields_to_user")):
        return True
    origin = meta.get("origin")
    if origin in {"web", "feishu", "hub_message"}:
        return False
    system_kind = str(meta.get("system_turn_kind") or "")
    if (
        origin in {"scheduled_task", "event_wake", "wake", "tidy", "patrol"}
        or system_kind in {"event_wake", "wake", "tidy", "patrol"}
        or bool(meta.get("event_wake"))
        or bool(meta.get("scheduled_task_id"))
    ):
        return True
    tid = turn_id or ""
    if origin is None and tid.startswith(("scheduled-", "patrol-", "liveness:")):
        return True
    return False


def extract_unpersisted_cancelled_turns_from_events(
    events: Sequence[AgentStreamEvent],
) -> List[InterruptedTurnContext]:
    """Recover user-cancelled turns from durable stream events when no turn has
    completed yet in the underlying provider session."""
    if not events:
        return []
    for ev in events:
        if ev.type == AgentStreamEventType.TURN_COMPLETED and ev.payload.get("status") in {
            "completed",
            "success",
        }:
            return []

    turns_by_id: Dict[str, Dict[str, Any]] = {}
    turn_order: List[str] = []
    for ev in events:
        tid = ev.turn_id
        if not isinstance(tid, str) or not tid:
            continue
        if ev.type == AgentStreamEventType.TURN_STARTED:
            if tid not in turns_by_id:
                turn_order.append(tid)
            summary = ev.payload.get("summary")
            attachments = ev.payload.get("attachments")
            nested_meta = ev.payload.get("metadata")
            merged_meta: Dict[str, Any] = dict(nested_meta) if isinstance(nested_meta, dict) else {}
            for k in (
                "origin",
                "yields_to_user",
                "event_wake",
                "system_turn_kind",
                "scheduled_task_id",
            ):
                if k in ev.payload and k not in merged_meta:
                    merged_meta[k] = ev.payload[k]
            turns_by_id[tid] = {
                "turn_id": tid,
                "user_text": clean_user_prompt_text(summary if isinstance(summary, str) else ""),
                "attachments": attachments if isinstance(attachments, list) else [],
                "metadata": merged_meta,
                "tools": {},
                "tool_order": [],
                "assistant_chunks": [],
                "completed_payload": None,
            }
            continue
        bucket = turns_by_id.get(tid)
        if bucket is None:
            continue
        if isinstance(ev.payload, dict) and ev.payload.get("subagent_thread"):
            continue
        if ev.type == AgentStreamEventType.TOOL_CALL_STARTED:
            cid = ev.call_id or ev.payload.get("tool_call_id")
            if isinstance(cid, str) and cid:
                if cid not in bucket["tools"]:
                    bucket["tool_order"].append(cid)
                bucket["tools"][cid] = {
                    "name": str(ev.payload.get("name") or "Tool"),
                    "args": (
                        dict(ev.payload.get("args") or {})
                        if isinstance(ev.payload.get("args"), dict)
                        else {}
                    ),
                    "status": None,
                    "result": None,
                }
        elif ev.type == AgentStreamEventType.TOOL_CALL_COMPLETED:
            cid = ev.call_id or ev.payload.get("tool_call_id")
            if isinstance(cid, str) and cid:
                entry = bucket["tools"].get(cid)
                if entry is None:
                    bucket["tool_order"].append(cid)
                    entry = {
                        "name": str(ev.payload.get("name") or "Tool"),
                        "args": (
                            dict(ev.payload.get("args") or {})
                            if isinstance(ev.payload.get("args"), dict)
                            else {}
                        ),
                        "status": None,
                        "result": None,
                    }
                    bucket["tools"][cid] = entry
                if isinstance(ev.payload.get("name"), str) and ev.payload.get("name"):
                    entry["name"] = str(ev.payload["name"])
                if isinstance(ev.payload.get("args"), dict) and ev.payload.get("args"):
                    entry["args"] = dict(ev.payload["args"])
                entry["status"] = str(ev.payload.get("status") or "completed")
                entry["result"] = ev.payload.get("result")
        elif ev.type == AgentStreamEventType.TEXT_DELTA:
            chunk = ev.payload.get("text")
            if isinstance(chunk, str) and chunk:
                if ev.payload.get("snapshot") is True:
                    bucket["assistant_chunks"] = [chunk]
                else:
                    bucket["assistant_chunks"].append(chunk)
        elif ev.type == AgentStreamEventType.TURN_COMPLETED:
            bucket["completed_payload"] = dict(ev.payload)

    recovered: List[InterruptedTurnContext] = []
    for tid in turn_order:
        bucket = turns_by_id[tid]
        comp = bucket.get("completed_payload")
        if not isinstance(comp, dict):
            continue
        if comp.get("status") != "cancelled":
            continue
        if (
            comp.get("delivery_rejected") is True
            or comp.get("delivery_uncertain") is True
            or comp.get("runtime_interrupted") is True
            or comp.get("error")
        ):
            continue
        if is_background_turn_metadata(tid, bucket.get("metadata")):
            continue
        tool_summaries: List[InterruptedToolSummary] = []
        for cid in bucket["tool_order"]:
            tinfo = bucket["tools"].get(cid)
            if not tinfo or tinfo.get("status") not in {"completed", "failed"}:
                continue
            tool_summaries.append(
                summarize_tool_call(
                    cid,
                    tinfo["name"],
                    tinfo["args"],
                    tinfo["status"],
                    tinfo["result"],
                )
            )
        draft = "".join(bucket["assistant_chunks"]).strip()
        if not draft and isinstance(comp.get("assistant_text"), str):
            draft = comp["assistant_text"].strip()
        att_ids = [
            str(att.get("id"))
            for att in bucket["attachments"]
            if isinstance(att, dict) and isinstance(att.get("id"), str) and att.get("id")
        ]
        ctx = InterruptedTurnContext(
            turn_id=tid,
            user_text=bucket["user_text"],
            images=[],
            attachment_ids=att_ids,
            image_count=len(bucket["attachments"]),
            tool_summaries=tool_summaries[:_MAX_TOOL_SUMMARIES_PER_TURN],
            assistant_draft=draft,
        )
        if ctx.has_content():
            recovered.append(ctx)
    return recovered[-_MAX_INTERRUPTED_TURNS:]
