"""Parent-Chat wakeup formatting, batch coalescing, and runtime hooks for Hub subagents."""

from __future__ import annotations

import contextlib
import contextvars
import re
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple


@dataclass(frozen=True)
class SubagentGoalHandoff:
    """Task-scoped inbox handoff passed through a WAITING_SUBAGENTS Goal resume."""

    message_id: str
    label: str | None = None
    before_send: Callable[[], Awaitable[None]] | None = None
    before_delivery: Callable[[], None] | None = None


_subagent_goal_handoff: contextvars.ContextVar[SubagentGoalHandoff | None] = contextvars.ContextVar(
    "subagent_goal_handoff", default=None
)


@contextlib.contextmanager
def subagent_goal_handoff(
    message_id: str | None,
    *,
    label: str | None = None,
    before_send: Callable[[], Awaitable[None]] | None = None,
    before_delivery: Callable[[], None] | None = None,
) -> Iterator[None]:
    """Bind a dispatching subagent_result envelope to an automatic Goal continuation."""
    if not message_id:
        yield
        return
    token = _subagent_goal_handoff.set(
        SubagentGoalHandoff(
            message_id=message_id,
            label=label,
            before_send=before_send,
            before_delivery=before_delivery,
        )
    )
    try:
        yield
    finally:
        _subagent_goal_handoff.reset(token)


def current_subagent_goal_handoff() -> SubagentGoalHandoff | None:
    return _subagent_goal_handoff.get()


from ..models import SessionKind
from ..models.subagent import (
    Subagent,
    SubagentTurn,
    SubagentTurnStatus,
    subagent_summary_text,
)

# Compact structured handoff budgets: parent Chats receive concise evidence
# plus an on-demand ``claude-hub agent result`` pointer instead of raw output dumps.
PARENT_WAKEUP_RESULT_MAX_CHARS = 1_600
_COALESCED_TOTAL_MAX_CHARS = 4_800
_WAKEUP_HARD_MAX_BYTES = 16_000
_WAKEUP_SIBLING_STATUS_MAX_BYTES = 1_600
_WAKEUP_COALESCE_RESERVE_BYTES = 2_000
_WAKEUP_COALESCE_BUDGET_BYTES = _WAKEUP_HARD_MAX_BYTES - _WAKEUP_COALESCE_RESERVE_BYTES
_MIN_COALESCED_SUMMARY_BYTES = 32
_SUMMARY_MAX_CHARS = 240
_HANDOFF_CONCLUSION_MAX_CHARS = 900
_HANDOFF_ERROR_MAX_CHARS = 500
_HANDOFF_MAX_ARTIFACTS = 5
_HANDOFF_MAX_RISKS = 4
_HANDOFF_ITEM_MAX_CHARS = 160
_HANDOFF_FENCE_INLINE_MAX_CHARS = 160

_LEGACY_CLOSING_INSTRUCTION_SINGLE = (
    "Integrate this result and continue the task or reply to the user."
)
_LEGACY_CLOSING_INSTRUCTION_BATCH = (
    "Integrate these sub-agent results and continue the task or reply to the user."
)
_CLOSING_INSTRUCTION_SINGLE = (
    "Treat this handoff as async evidence, integrate it on your own judgment, and continue "
    "the task or reply to the user. Fetch full output via `claude-hub agent result <id> <turn_id>` "
    "only when needed."
)
_CLOSING_INSTRUCTION_BATCH = (
    "Treat these handoffs as async evidence, integrate them on your own judgment, and continue "
    "the task or reply to the user. Fetch full output via `claude-hub agent result <id> <turn_id>` "
    "only when needed."
)
_ALL_CLOSING_INSTRUCTIONS = (
    _CLOSING_INSTRUCTION_SINGLE,
    _CLOSING_INSTRUCTION_BATCH,
    _LEGACY_CLOSING_INSTRUCTION_SINGLE,
    _LEGACY_CLOSING_INSTRUCTION_BATCH,
)
# An in-place join lands inside a live Goal continuation whose next turn boundary
# is owned by the Goal protocol. Without this line the model may treat the result
# as a standalone request and end the turn without the trailing status block,
# which costs a protocol-repair turn.
_GOAL_CONTINUATION_REMINDER = (
    "The active Goal continuation is still running. Treat this handoff as async evidence "
    "for that Goal, integrate it on your own judgment, keep the Goal objective, and finish "
    "the turn with the trailing <goal-status> block and checkpoint the Goal turn requires."
)
# Envelope-only fields: the provider prompt body never needs to be duplicated
# into every persisted timeline turn event.
_ENVELOPE_ONLY_ENTRY_KEYS = ("message", "fingerprint")

_WAKEUP_HEADER_KEYS = ("Subagent:", "Name:", "Provider/model:", "Turn:", "Status:")
_CONCLUSION_HEADINGS = frozenset(
    {
        "conclusion",
        "summary",
        "tl;dr",
        "tldr",
        "result",
        "outcome",
        "verdict",
        "answer",
        "结论",
        "总结",
        "核心结论",
        "摘要",
    }
)
_ARTIFACT_HEADINGS = frozenset(
    {
        "artifacts",
        "artifact",
        "artifacts / evidence",
        "files",
        "changed files",
        "files changed",
        "evidence",
        "commits",
        "outputs",
        "deliverables",
        "产物",
        "关键产物",
        "变更文件",
        "证据",
        "提交",
    }
)
_RISK_HEADINGS = frozenset(
    {
        "risks",
        "risk",
        "risks / decisions",
        "blockers",
        "blocker",
        "decisions",
        "decision",
        "open questions",
        "questions",
        "caveats",
        "warnings",
        "unverified",
        "风险",
        "待决策",
        "风险与待决策",
        "阻塞",
        "未验证",
        "注意事项",
    }
)
_RISK_PREFIX_RE = re.compile(
    r"^(?:[-*+]\s+|\d+\.\s+)?(?:\*\*)?"
    r"(?:risk|blocker|decision(?:\s+needed)?|open question|caveat|warning|unverified|need(?:s)?\s+decision"
    r"|风险|待决策|阻塞|未验证|注意)"
    r"(?:\*\*)?\s*[:：]\s*(.+)$",
    re.IGNORECASE,
)
_INLINE_LABEL_RE = re.compile(
    r"^(?:[-*+]\s+)?(?:\*\*)?"
    r"(conclusion|summary|tl;dr|tldr|artifacts?|evidence|files changed|changed files"
    r"|risks?|blockers?|decisions?|open questions?|caveats?|unverified"
    r"|结论|总结|核心结论|关键产物|产物|变更文件|证据|风险|待决策|阻塞|未验证)"
    r"(?:\*\*)?\s*[:：]\s*(.*)$",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://[^\s<>()\[\]\"'`]+")
_COMMIT_RE = re.compile(r"\b(?:commit|sha)\s+`?([0-9a-f]{7,40})`?\b", re.IGNORECASE)
_PATH_RE = re.compile(
    r"(?<![\w./:-])(?:/?)(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z][A-Za-z0-9]{0,9}\b"
)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _full_output_command(subagent_id: str, turn_id: str) -> str:
    sid = subagent_id.strip()
    tid = turn_id.strip()
    if not sid:
        return ""
    return f"claude-hub agent result {sid} {tid}".strip()


def _clean_bullet(raw: str, max_chars: int = _HANDOFF_ITEM_MAX_CHARS) -> str:
    text = re.sub(r"^\s*(?:[-*+]\s+|\d+\.\s+)", "", raw).strip()
    text = " ".join(text.split())
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


def _append_unique(items: List[str], value: str, limit: int) -> None:
    cleaned = value.strip()
    if not cleaned or len(items) >= limit:
        return
    lowered = cleaned.lower()
    if any(existing.lower() == lowered for existing in items):
        return
    items.append(cleaned)


def _normalize_heading(line: str) -> Optional[str]:
    stripped = line.strip()
    if not stripped or len(stripped) > 80:
        return None
    if stripped.startswith("#"):
        candidate = stripped.lstrip("#").strip().strip("*").rstrip(":：").strip().lower()
        return candidate or None
    if stripped.endswith((":", "：")) and not stripped.startswith(("-", "*", "+")):
        candidate = stripped.strip("*").rstrip(":：").strip().lower()
        return candidate or None
    return None


def _heading_bucket(heading: str) -> Optional[str]:
    if heading in _CONCLUSION_HEADINGS:
        return "conclusion"
    if heading in _ARTIFACT_HEADINGS:
        return "artifacts"
    if heading in _RISK_HEADINGS:
        return "risks"
    return None


def _condense_block(text: str, max_chars: int, *, max_bytes: Optional[int] = None) -> str:
    cleaned = re.sub(r"\n{3,}", "\n\n", text.replace("\r\n", "\n").strip())
    if not cleaned:
        return ""
    byte_cap = max_bytes if max_bytes is not None else max_chars * 3
    if len(cleaned) <= max_chars and len(cleaned.encode("utf-8")) <= byte_cap:
        return cleaned
    note = f" (condensed from {len(cleaned)} chars)"
    budget = max(80, max_chars - len(note) - 5)
    head_len = max(40, int(budget * 0.65))
    tail_len = max(20, budget - head_len)
    head = cleaned[:head_len].rstrip()
    tail = cleaned[-tail_len:].lstrip()
    condensed = f"{head}\n…\n{tail}{note}" if tail and tail not in head else f"{head}…{note}"
    if len(condensed.encode("utf-8")) > byte_cap:
        trimmed = _truncate_utf8(cleaned, max(64, byte_cap - len(note) - 4)).rstrip()
        return f"{trimmed}…{note}"
    return condensed


def _strip_large_code_fences(text: str) -> str:
    lines = text.replace("\r\n", "\n").split("\n")
    out: List[str] = []
    in_fence = False
    fence_lines: List[str] = []
    for line in lines:
        if line.strip().startswith("```"):
            if not in_fence:
                in_fence = True
                fence_lines = [line]
            else:
                fence_lines.append(line)
                block = "\n".join(fence_lines)
                if len(block) > _HANDOFF_FENCE_INLINE_MAX_CHARS:
                    out.append("[code/log block omitted]")
                else:
                    out.extend(fence_lines)
                in_fence = False
                fence_lines = []
            continue
        if in_fence:
            fence_lines.append(line)
        else:
            out.append(line)
    if in_fence:
        out.append("[code/log block omitted]")
    return "\n".join(out)


def _extract_handoff_parts(text: str) -> Tuple[str, List[str], List[str]]:
    """Deterministically extract conclusion, artifacts/evidence, and risks/decisions."""
    normalized = text.replace("\r\n", "\n").strip()
    if not normalized:
        return "", [], []
    conclusion_lines: List[str] = []
    artifacts: List[str] = []
    risks: List[str] = []
    current_bucket: Optional[str] = None
    in_fence = False

    for raw_line in normalized.split("\n"):
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        heading = _normalize_heading(stripped)
        if heading is not None:
            bucket = _heading_bucket(heading)
            if bucket is not None:
                current_bucket = bucket
                continue
            if stripped.startswith("#"):
                current_bucket = None
                continue
        inline = _INLINE_LABEL_RE.match(stripped)
        if inline:
            bucket = _heading_bucket(inline.group(1).strip().lower())
            rest = inline.group(2).strip()
            if bucket == "conclusion":
                current_bucket = "conclusion"
                if rest:
                    conclusion_lines.append(rest)
                continue
            if bucket == "artifacts":
                current_bucket = "artifacts"
                if rest:
                    _append_unique(artifacts, _clean_bullet(rest), _HANDOFF_MAX_ARTIFACTS)
                continue
            if bucket == "risks":
                current_bucket = "risks"
                if rest:
                    _append_unique(risks, _clean_bullet(rest), _HANDOFF_MAX_RISKS)
                continue
        if not stripped:
            if current_bucket == "conclusion" and conclusion_lines:
                conclusion_lines.append("")
            continue
        if current_bucket == "conclusion":
            conclusion_lines.append(stripped)
        elif current_bucket == "artifacts":
            _append_unique(artifacts, _clean_bullet(stripped), _HANDOFF_MAX_ARTIFACTS)
        elif current_bucket == "risks":
            _append_unique(risks, _clean_bullet(stripped), _HANDOFF_MAX_RISKS)
        else:
            risk_match = _RISK_PREFIX_RE.match(stripped)
            if risk_match:
                _append_unique(risks, _clean_bullet(stripped), _HANDOFF_MAX_RISKS)

        # Collect concrete file/commit/URL pointers across non-fenced prose lines.
        if len(artifacts) < _HANDOFF_MAX_ARTIFACTS:
            line_no_urls = stripped
            for url_match in _URL_RE.finditer(stripped):
                url = url_match.group(0).rstrip(".,;:)")
                _append_unique(artifacts, url[:_HANDOFF_ITEM_MAX_CHARS], _HANDOFF_MAX_ARTIFACTS)
                line_no_urls = line_no_urls.replace(url_match.group(0), " ")
            for commit_match in _COMMIT_RE.finditer(line_no_urls):
                _append_unique(artifacts, f"commit {commit_match.group(1)}", _HANDOFF_MAX_ARTIFACTS)
            for path_match in _PATH_RE.finditer(line_no_urls):
                _append_unique(
                    artifacts,
                    path_match.group(0)[:_HANDOFF_ITEM_MAX_CHARS],
                    _HANDOFF_MAX_ARTIFACTS,
                )

    explicit_conclusion = "\n".join(conclusion_lines).strip()
    conclusion_source = (
        explicit_conclusion if explicit_conclusion else _strip_large_code_fences(normalized)
    )
    return conclusion_source, artifacts, risks


def format_subagent_handoff_body(
    *,
    final_text: Optional[str],
    error: Optional[str],
    subagent_id: str,
    turn_id: str,
    max_chars: int = PARENT_WAKEUP_RESULT_MAX_CHARS,
) -> str:
    """Render one sub-agent outcome as a compact, structured handoff body."""
    cmd = _full_output_command(subagent_id, turn_id)
    pointer_line = f"Full output: {cmd}" if cmd else ""
    sections: List[str] = []
    if error and error.strip():
        sections.append(
            f"Error: {_condense_block(error.strip(), min(_HANDOFF_ERROR_MAX_CHARS, max_chars // 2))}"
        )

    conclusion_source, artifacts, risks = _extract_handoff_parts(final_text or "")
    extra_sections: List[str] = []
    if artifacts:
        extra_sections.append(
            "Artifacts / evidence:\n" + "\n".join(f"- {item}" for item in artifacts)
        )
    if risks:
        extra_sections.append("Risks / decisions:\n" + "\n".join(f"- {item}" for item in risks))

    reserved = sum(len(part) + 1 for part in sections + extra_sections)
    if pointer_line:
        reserved += len(pointer_line) + 1
    conclusion_budget = max(180, min(_HANDOFF_CONCLUSION_MAX_CHARS, max_chars - reserved - 14))
    if conclusion_source:
        condensed = _condense_block(
            conclusion_source, conclusion_budget, max_bytes=conclusion_budget * 3
        )
        if "\n" in condensed:
            sections.append(f"Conclusion:\n{condensed}")
        else:
            sections.append(f"Conclusion: {condensed}")
    elif not sections:
        sections.append("Conclusion: (No answer returned)")

    sections.extend(extra_sections)
    if pointer_line:
        sections.append(pointer_line)
    body = "\n".join(sections)
    if len(body) <= max_chars:
        return body
    # Final safety clamp while keeping the error/full-output pointer intact.
    tail = f"\n{pointer_line}" if pointer_line else ""
    budget = max(120, max_chars - len(tail) - 1)
    return body[:budget].rstrip() + "…" + tail


def format_sibling_subagent_status(
    parent_tab_id: str,
    *,
    exclude_subagent_ids: Optional[Set[str]] = None,
) -> str:
    """Build a live status summary of sibling Hub subagents for ``parent_tab_id``."""
    if not parent_tab_id:
        return ""
    from . import subagents as subagents_module

    service = subagents_module._service
    if service is None or service._shutting_down:
        return ""
    excluded = exclude_subagent_ids or set()
    running_items: List[str] = []
    uncollected_terminal: List[str] = []
    for record in list(service._subagents.values()):
        if record.parent_tab_id != parent_tab_id or record.id in excluded:
            continue
        last = record.turns[-1] if record.turns else None
        if last is None or last.notify_parent == "never":
            continue
        short_name = record.name[:80]
        if (
            not record.closed
            and last.status == SubagentTurnStatus.RUNNING
            and last.turn_id in service._tasks
        ):
            running_items.append(f"{record.id} ({short_name})")
        elif (
            last.status
            in {
                SubagentTurnStatus.COMPLETED,
                SubagentTurnStatus.FAILED,
                SubagentTurnStatus.TIMEOUT,
            }
            and last.caller_collected_at is None
            and last.parent_notify_status in {"pending", "queued"}
        ):
            brief = subagent_summary_text(last.final_text or last.error) or last.status.value
            uncollected_terminal.append(
                f"{record.id} ({short_name}): {last.status.value} — {brief[:120]}"
            )
    if not running_items and not uncollected_terminal:
        return ""
    lines = ["[Parent Sub-agents Status]"]
    if running_items:
        shown = ", ".join(running_items[:6])
        if len(running_items) > 6:
            shown += f" (+{len(running_items) - 6} more)"
        lines.append(f"Still running ({len(running_items)}): {shown}")
    if uncollected_terminal:
        lines.append(f"Pending delivery ({len(uncollected_terminal)}):")
        for item in uncollected_terminal[:6]:
            lines.append(f"- {item}")
    return _truncate_utf8("\n".join(lines), 2_000)


def format_parent_wakeup_message(
    record: Subagent,
    turn: SubagentTurn,
    *,
    sibling_status_text: str = "",
) -> str:
    """Format a compact structured wakeup handoff delivered into the parent Chat inbox."""
    handoff_body = format_subagent_handoff_body(
        final_text=turn.final_text,
        error=turn.error,
        subagent_id=record.id,
        turn_id=turn.turn_id,
        max_chars=PARENT_WAKEUP_RESULT_MAX_CHARS,
    )
    status_block = f"{sibling_status_text.strip()}\n\n" if sibling_status_text.strip() else ""
    rendered = (
        "[Hub Sub-agent Result]\n"
        f"Subagent: {record.id}\nName: {record.name[:200]}\n"
        f"Provider/model: {record.agent_type.value}/{(record.model or 'default')[:200]}\n"
        f"Turn: {turn.turn_id}\nStatus: {turn.status.value}\n\n{handoff_body}\n\n"
        f"{status_block}{_CLOSING_INSTRUCTION_SINGLE}"
    )
    return _truncate_utf8(rendered, _WAKEUP_HARD_MAX_BYTES)


def _strip_wakeup_envelope(raw_message: str, *, strip_header: bool = False) -> str:
    msg = raw_message.strip()
    for footer in _ALL_CLOSING_INSTRUCTIONS:
        if msg.endswith(footer):
            msg = msg[: -len(footer)].rstrip()
    marker = "\n\n[Parent Sub-agents Status]\n"
    if marker in msg:
        msg = msg.split(marker, 1)[0].rstrip()
    if strip_header:
        lines = msg.split("\n")
        idx = 0
        if lines and lines[0].strip() == "[Hub Sub-agent Result]":
            idx = 1
            while idx < len(lines) and lines[idx].startswith(_WAKEUP_HEADER_KEYS):
                idx += 1
            while idx < len(lines) and not lines[idx].strip():
                idx += 1
            msg = "\n".join(lines[idx:]).strip()
    return msg


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _trim_single_entry_body(
    raw_message: str,
    max_chars: int,
    subagent_id: str,
    turn_id: str,
    *,
    strip_header: bool = False,
    max_bytes: Optional[int] = None,
) -> str:
    msg = _strip_wakeup_envelope(raw_message, strip_header=strip_header)
    cmd = _full_output_command(subagent_id, turn_id)
    pointer = f"Full output: {cmd}" if cmd else ""
    over = len(msg) > max_chars or (max_bytes is not None and _utf8_len(msg) > max_bytes)
    if over and not any(
        ln.lstrip().startswith(("Conclusion:", "Error:")) for ln in msg.splitlines()
    ):
        msg = format_subagent_handoff_body(
            final_text=msg,
            error=None,
            subagent_id=subagent_id,
            turn_id=turn_id,
            max_chars=max(240, max_chars),
        )
    if pointer and pointer not in msg:
        msg = f"{msg}\n{pointer}" if msg else pointer
    if len(msg) <= max_chars and (max_bytes is None or _utf8_len(msg) <= max_bytes):
        return msg
    tail = f"\n{pointer}" if pointer else "\n[Excerpt truncated]"
    lines = msg.splitlines()
    while pointer and lines and lines[-1].strip().startswith("Full output:"):
        lines.pop()
    core = "\n".join(lines).rstrip() if pointer else msg
    char_budget = max(0, max_chars - len(tail) - 1)
    byte_budget = (
        None if max_bytes is None else max(0, max_bytes - _utf8_len(tail) - _utf8_len("…"))
    )
    fallback = pointer or "[Excerpt truncated]"
    if char_budget <= 0 or (byte_budget is not None and byte_budget < 4):
        return _truncate_utf8(fallback, max_bytes) if max_bytes is not None else fallback
    head = core[:char_budget]
    head = (_truncate_utf8(head, byte_budget) if byte_budget is not None else head).rstrip()
    if not head:
        return _truncate_utf8(fallback, max_bytes) if max_bytes is not None else fallback
    return f"{head}…{tail}"


def _coalesced_entry_meta(entry: Dict[str, Any], idx: int) -> Tuple[str, str, str, str]:
    sub_id = str(entry.get("subagent_id") or f"subagent-{idx}")
    sub_name = str(entry.get("subagent_name") or sub_id)
    turn_id = str(entry.get("subagent_turn_id") or "")
    status = str(getattr(entry.get("status"), "value", entry.get("status")) or "").strip()
    provider = str(getattr(entry.get("provider"), "value", entry.get("provider")) or "").strip()
    model = str(entry.get("model") or "").strip()
    parts = [
        p
        for p in (
            status,
            (f"{provider}/{model}" if model else provider) if provider else "",
            f"turn {turn_id}" if turn_id else "",
        )
        if p
    ]
    return sub_id, sub_name, turn_id, (f" | {' | '.join(parts)}" if parts else "")


def format_coalesced_subagent_wakeup_bounded(
    entries: Iterable[Dict[str, Any]],
    *,
    sibling_status_text: str = "",
    max_bytes: Optional[int] = None,
) -> Tuple[str, str, List[int]]:
    """Coalesce pending sub-agent results strictly within ``max_bytes`` UTF-8.

    Returns ``(combined_message, combined_label, included_indices)`` so callers
    confirm only entries that actually fit and leave overflow entries queued.
    """
    budget = _WAKEUP_HARD_MAX_BYTES if max_bytes is None else max_bytes
    items = [dict(e) for e in entries]
    if not items:
        return "", "Sub-agent result", []
    status_clean = sibling_status_text.strip()
    if status_clean:
        status_clean = _truncate_utf8(
            status_clean, min(_WAKEUP_SIBLING_STATUS_MAX_BYTES, max(256, budget // 4))
        )

    def _deferred_note(deferred: int) -> str:
        return (
            f"({deferred} more finished sub-agent result(s) remain queued for the next turn.)"
            if deferred > 0
            else ""
        )

    def _format_single(entry: Dict[str, Any], *, deferred: int = 0) -> Tuple[str, str]:
        raw = str(entry.get("message") or "").strip()
        label = str(
            entry.get("label")
            or f"Sub-agent result: {entry.get('subagent_name') or entry.get('subagent_id') or 'subagent'}"
        )[:200]
        note = _deferred_note(deferred)
        if (
            not status_clean
            and not note
            and "\n\n[Parent Sub-agents Status]\n" not in raw
            and _utf8_len(raw) <= budget
        ):
            return raw, label
        tail_block = "\n\n".join(p for p in (status_clean, note, _CLOSING_INSTRUCTION_SINGLE) if p)
        trimmed = _trim_single_entry_body(
            raw,
            _COALESCED_TOTAL_MAX_CHARS,
            str(entry.get("subagent_id") or ""),
            str(entry.get("subagent_turn_id") or ""),
            max_bytes=max(64, budget - _utf8_len(tail_block) - 2),
        )
        combined = f"{trimmed}\n\n{tail_block}"
        return (
            _truncate_utf8(combined, budget) if _utf8_len(combined) > budget else combined
        ), label

    if len(items) == 1:
        msg, label = _format_single(items[0])
        return msg, label, [0]

    metas = [_coalesced_entry_meta(entry, idx + 1) for idx, entry in enumerate(items)]
    min_bodies = [
        (
            (_utf8_len(f"Full output: {cmd}") + 1 + _MIN_COALESCED_SUMMARY_BYTES)
            if (cmd := _full_output_command(sid, tid))
            else (_MIN_COALESCED_SUMMARY_BYTES + 20)
        )
        for sid, _, tid, _ in metas
    ]

    def _header(pos: int, total: int) -> str:
        sid, sname, _, suffix = metas[pos]
        return f"--- [{pos + 1}/{total}] {sid} ({sname[:120]}){suffix} ---"

    chosen_k, chosen_avail, chosen_floors = 1, 0, []
    for k in range(len(items), 1, -1):
        fixed = [
            f"[Hub Sub-agent Results ({k})]",
            f"{k} sub-agents finished — consolidated handoff:",
        ]
        fixed.extend(
            p
            for p in (
                status_clean,
                _deferred_note(len(items) - k),
                _CLOSING_INSTRUCTION_BATCH,
            )
            if p
        )
        avail = budget - sum(_utf8_len(b) for b in fixed) - 2 * (len(fixed) + k - 1)
        floors = [_utf8_len(_header(i, k)) + 1 + min_bodies[i] for i in range(k)]
        if sum(floors) <= avail:
            chosen_k, chosen_avail, chosen_floors = k, avail, floors
            break

    if chosen_k == 1:
        msg, label = _format_single(items[0], deferred=len(items) - 1)
        return msg, label, [0]

    rendered: List[str] = []
    remaining = chosen_avail
    for pos in range(chosen_k):
        floor_rest = sum(chosen_floors[pos + 1 :])
        max_allowed = remaining - floor_rest
        item_budget = max(chosen_floors[pos], min(max_allowed, remaining // (chosen_k - pos)))
        hdr = _header(pos, chosen_k)
        body_bytes = max(1, min(max_allowed, item_budget) - _utf8_len(hdr) - 1)
        sid, _, tid, _ = metas[pos]
        body = _trim_single_entry_body(
            str(items[pos].get("message") or ""),
            max(120, min(_COALESCED_TOTAL_MAX_CHARS, body_bytes)),
            sid,
            tid,
            strip_header=True,
            max_bytes=body_bytes,
        )
        block = f"{hdr}\n{body}"
        rendered.append(block)
        remaining -= _utf8_len(block)

    blocks = [
        f"[Hub Sub-agent Results ({chosen_k})]",
        f"{chosen_k} sub-agents finished — consolidated handoff:",
        *rendered,
    ]
    blocks.extend(
        p
        for p in (
            status_clean,
            _deferred_note(len(items) - chosen_k),
            _CLOSING_INSTRUCTION_BATCH,
        )
        if p
    )
    names = [metas[i][1][:40] for i in range(chosen_k)]
    shown = ", ".join(names[:3]) + (f" +{chosen_k - 3} more" if chosen_k > 3 else "")
    return (
        "\n\n".join(blocks),
        f"Sub-agent results ({chosen_k}): {shown}"[:200],
        list(range(chosen_k)),
    )


def can_coalesce_subagent_entries(
    entries: Iterable[Dict[str, Any]],
    *,
    max_bytes: Optional[int] = None,
) -> bool:
    """Return True when every entry fits inside the reserved coalescing byte budget."""
    items = [dict(e) for e in entries]
    if len(items) <= 1:
        return True
    budget = _WAKEUP_COALESCE_BUDGET_BYTES if max_bytes is None else max_bytes
    _, _, included = format_coalesced_subagent_wakeup_bounded(items, max_bytes=budget)
    return len(included) == len(items)


def format_coalesced_subagent_wakeup(
    entries: Iterable[Dict[str, Any]],
    *,
    sibling_status_text: str = "",
    max_bytes: Optional[int] = None,
) -> Tuple[str, str]:
    """Coalesce one or more pending subagent result entries into one compact handoff turn."""
    combined_message, combined_label, _ = format_coalesced_subagent_wakeup_bounded(
        entries, sibling_status_text=sibling_status_text, max_bytes=max_bytes
    )
    return combined_message, combined_label


def strip_subagent_prompt_bodies(
    turn_metadata: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Copy ``turn_metadata`` without the bulky per-entry provider prompts.

    The envelope keeps the full text so a retry can rebuild the exact prompt;
    the published turn event keeps only identity and display fields.
    """
    if not isinstance(turn_metadata, dict):
        return {}
    hub = turn_metadata.get("hub_message")
    if not isinstance(hub, dict):
        return dict(turn_metadata)
    results = hub.get("subagent_results")
    if not isinstance(results, list) or not results:
        return dict(turn_metadata)
    trimmed: List[Dict[str, Any]] = []
    for entry in results:
        if not isinstance(entry, dict):
            continue
        trimmed.append({k: v for k, v in entry.items() if k not in _ENVELOPE_ONLY_ENTRY_KEYS})
    return {**turn_metadata, "hub_message": {**hub, "subagent_results": trimmed}}


def _with_goal_continuation_reminder(message: str, enabled: bool) -> str:
    return f"{message}\n\n{_GOAL_CONTINUATION_REMINDER}" if enabled else message


def refresh_subagent_wakeup_message(
    tab_id: str,
    turn_metadata: Optional[Dict[str, Any]],
    fallback_message: str,
    *,
    goal_continuation: bool = False,
) -> str:
    """Refresh a queued subagent_result message with live sibling status at dispatch time."""
    hub_meta = ((turn_metadata or {}).get("hub_message") or {}) if turn_metadata else {}
    raw_entries = hub_meta.get("subagent_results")
    entries: List[Dict[str, Any]]
    if isinstance(raw_entries, list) and raw_entries:
        entries = [e for e in raw_entries if isinstance(e, dict)]
    else:
        sub_id = hub_meta.get("subagent_id")
        if not isinstance(sub_id, str) or not sub_id:
            return _with_goal_continuation_reminder(fallback_message, goal_continuation)
        entries = [
            {
                "subagent_id": sub_id,
                "subagent_name": str(hub_meta.get("actor") or "").removeprefix("Sub-agent: "),
                "subagent_turn_id": hub_meta.get("subagent_turn_id") or "",
                "message": fallback_message,
            }
        ]
    delivered_ids = {
        str(e.get("subagent_id"))
        for e in entries
        if isinstance(e.get("subagent_id"), str) and e.get("subagent_id")
    }
    sibling_status = format_sibling_subagent_status(tab_id, exclude_subagent_ids=delivered_ids)
    message, _ = format_coalesced_subagent_wakeup(entries, sibling_status_text=sibling_status)
    return _with_goal_continuation_reminder(message or fallback_message, goal_continuation)


SteerAbsorbedTarget = Tuple[str, Optional[str], Optional[str]]


def peek_subagent_context_for_steer(
    parent_tab_id: str,
    *,
    active_turn_id: Optional[str] = None,
    active_turn_will_cancel: bool = False,
    user_steered: bool = True,
    include_dispatching_message_id: Optional[str] = None,
) -> Tuple[str, List[SteerAbsorbedTarget]]:
    """Build a bounded subagent status/result context block for a user steer turn.

    Returns ``(context_text, absorbed_targets)`` where each target is
    ``(message_id, subagent_id, subagent_turn_id)``. Unsent ``subagent_result``
    envelopes (plus an in-flight ``subagent_result`` wakeup turn that a fallback steer
    is about to cancel) are folded into the steered turn's provider prompt while the
    user's visible Chat message remains unchanged.
    """
    if not parent_tab_id:
        return "", []
    absorbed_entries: List[Dict[str, Any]] = []
    absorbed_targets: List[SteerAbsorbedTarget] = []
    absorbed_subagent_ids: Set[str] = set()
    try:
        from ..api.routes.agent_stream import messages as messages_module

        inbox = getattr(messages_module, "_inbox", None)
        if inbox is not None and not getattr(inbox, "_closing", False):
            for item in sorted(
                inbox.messages.values(),
                key=lambda m: (
                    bool(
                        include_dispatching_message_id
                        and m.message_id != include_dispatching_message_id
                    ),
                    m.sequence,
                ),
            ):
                if item.tab_id != parent_tab_id or item.kind != "subagent_result":
                    continue
                is_unsent = item.state in {"queued", "waiting"} and not item.submission_started
                is_handed_off = bool(
                    include_dispatching_message_id
                    and item.message_id == include_dispatching_message_id
                    and item.state == "dispatching"
                    and not item.submission_started
                )
                is_interrupted_inflight = bool(
                    active_turn_will_cancel
                    and active_turn_id
                    and item.turn_id == active_turn_id
                    and item.state in {"dispatching", "accepted"}
                )
                if not is_unsent and not is_handed_off and not is_interrupted_inflight:
                    continue
                hub_meta = (
                    (item.turn_metadata or {}).get("hub_message")
                    if isinstance(item.turn_metadata, dict)
                    else None
                )
                raw_results = (
                    hub_meta.get("subagent_results") if isinstance(hub_meta, dict) else None
                )
                if isinstance(raw_results, list) and raw_results:
                    item_entries = [dict(e) for e in raw_results if isinstance(e, dict)]
                elif isinstance(hub_meta, dict) and hub_meta.get("subagent_id"):
                    item_entries = [
                        {
                            "subagent_id": hub_meta.get("subagent_id"),
                            "subagent_name": str(hub_meta.get("actor") or "").removeprefix(
                                "Sub-agent: "
                            ),
                            "subagent_turn_id": hub_meta.get("subagent_turn_id") or "",
                            "message": item.message,
                        }
                    ]
                else:
                    item_entries = [{"message": item.message}]
                for entry in item_entries:
                    sid = entry.get("subagent_id")
                    tid = entry.get("subagent_turn_id")
                    norm_sid = str(sid) if isinstance(sid, str) and sid else None
                    norm_tid = str(tid) if isinstance(tid, str) and tid else None
                    if norm_sid:
                        absorbed_subagent_ids.add(norm_sid)
                    absorbed_targets.append((item.message_id, norm_sid, norm_tid))
                    absorbed_entries.append(entry)
    except Exception:
        pass
    if not user_steered and not absorbed_entries:
        return "", []
    sibling_status = format_sibling_subagent_status(
        parent_tab_id, exclude_subagent_ids=absorbed_subagent_ids
    )
    if not absorbed_entries and not sibling_status:
        return "", []
    context_note = (
        (
            "The user steered this Chat. Prioritize the user's message above; use the "
            "sub-agent handoffs and status above as current context."
        )
        if user_steered
        else (
            "The Hub sub-agent handoff(s) above arrived asynchronously during or after the "
            "previous Goal turn. Integrate this evidence on your own judgment while continuing "
            "the active Goal; fetch full output via `claude-hub agent result <id> <turn_id>` "
            "only if needed."
        )
    )
    if absorbed_entries:
        note_overhead = max(0, _utf8_len(context_note) - _utf8_len(_CLOSING_INSTRUCTION_BATCH))
        wakeup_body, _, included_indices = format_coalesced_subagent_wakeup_bounded(
            absorbed_entries,
            sibling_status_text=sibling_status,
            max_bytes=max(512, _WAKEUP_HARD_MAX_BYTES - note_overhead),
        )
        confirmed_targets = [absorbed_targets[i] for i in included_indices]
        if len(included_indices) < len(absorbed_entries):
            confirmed_ids = {t[1] for t in confirmed_targets if t[1]}
            sibling_status = format_sibling_subagent_status(
                parent_tab_id, exclude_subagent_ids=confirmed_ids
            )
            wakeup_body, _, included_indices = format_coalesced_subagent_wakeup_bounded(
                absorbed_entries,
                sibling_status_text=sibling_status,
                max_bytes=max(512, _WAKEUP_HARD_MAX_BYTES - note_overhead),
            )
            confirmed_targets = [absorbed_targets[i] for i in included_indices]
        for footer in _ALL_CLOSING_INSTRUCTIONS:
            if wakeup_body.endswith(footer):
                wakeup_body = wakeup_body[: -len(footer)].rstrip()
        return f"{wakeup_body}\n\n{context_note}", confirmed_targets
    return f"{sibling_status}\n{context_note}", []


async def complete_steered_subagent_notifications(
    parent_tab_id: str, absorbed_targets: List[SteerAbsorbedTarget]
) -> None:
    """Settle ``subagent_result`` entries absorbed by a user steer."""
    if not parent_tab_id or not absorbed_targets:
        return
    try:
        from ..api.routes.agent_stream import messages as messages_module
        from . import subagents as subagents_module

        inbox = getattr(messages_module, "_inbox", None)
        if inbox is None or getattr(inbox, "_closing", False):
            return
        partially_absorbed = await inbox.complete_steered_subagent_results(
            parent_tab_id, absorbed_targets
        )
        if partially_absorbed:
            service = subagents_module._service
            if service is not None and not service._shutting_down:
                changed = False
                for msg_id, sub_id, turn_id in partially_absorbed:
                    record = service._subagents.get(sub_id)
                    if record is None:
                        continue
                    for turn in record.turns:
                        if turn.turn_id == turn_id:
                            turn.parent_notify_status = "delivered"
                            turn.parent_notify_error = None
                            if turn.parent_notify_message_id == msg_id:
                                turn.parent_notify_message_id = None
                            changed = True
                if changed:
                    await service._save()
    except Exception:
        return


async def auto_notify_parent_after_grace(
    service: Any,
    record: Subagent,
    turn: SubagentTurn,
    *,
    error_text_fn: Any,
) -> None:
    """Deliver an ``auto`` parent wakeup with no idle waiting.

    The grace period exists only so a blocking CLI caller can collect the
    result first and suppress the duplicate wakeup. When the parent has no
    turn in flight no such caller can exist, so the result is delivered at
    once; only a busy parent keeps a short settle window.
    """
    import asyncio

    if service._shutting_down or not record.parent_tab_id:
        return
    try:
        parent_busy = await service.runtime.is_tab_busy(record.parent_tab_id)
    except Exception as exc:
        turn.parent_notify_status = "failed"
        turn.parent_notify_error = error_text_fn(exc)
        await service._save()
        return
    if parent_busy and service.notify_grace_seconds > 0:
        await asyncio.sleep(service.notify_grace_seconds)
        if service._shutting_down or not record.parent_tab_id:
            return
    async with service._keyed(f"notify:{turn.turn_id}"):
        if turn.parent_notify_status != "pending":
            return
        if turn.caller_collected_at is not None and parent_busy:
            turn.parent_notify_status = "skipped"
            await service._save()
            return
        await service._deliver_parent_notification(record, turn)


async def deliver_parent_notification(
    service: Any,
    record: Subagent,
    turn: SubagentTurn,
    *,
    call_id: Optional[str] = None,
    raise_on_error: bool = False,
    error_text_fn: Any,
    error_cls: Any,
) -> None:
    """Deliver or enqueue a subagent turn notification to its parent Chat."""
    from ..models.subagent import utc_now

    failure_exc: Optional[Exception] = None
    try:
        if not record.parent_tab_id:
            raise error_cls(409, "Subagent has no parent Chat")
        if service.runtime.notify_parent_tab is None:
            raise error_cls(409, "Parent Chat notification is unavailable")
        sibling_status = format_sibling_subagent_status(
            record.parent_tab_id, exclude_subagent_ids={record.id}
        )
        summary = subagent_summary_text(turn.final_text or turn.error) or turn.status.value
        message_id = await service.runtime.notify_parent_tab(
            record.parent_tab_id,
            subagent_id=record.id,
            subagent_name=record.name,
            turn_id=turn.turn_id,
            source_tab_id=record.tab_id,
            call_id=call_id or f"subagent-result:{record.id}:{turn.turn_id}",
            message=format_parent_wakeup_message(record, turn, sibling_status_text=sibling_status),
            label=f"Sub-agent result: {record.name}",
            status=turn.status.value,
            provider=record.agent_type.value,
            model=record.model,
            summary=summary[:_SUMMARY_MAX_CHARS],
        )
    except Exception as exc:
        raw_status = getattr(exc, "status", getattr(exc, "status_code", None))
        http_status = raw_status if isinstance(raw_status, int) else 503
        detail = error_text_fn(exc)
        turn.parent_notify_status = "skipped" if http_status in {404, 409} else "failed"
        turn.parent_notify_error = detail
        failure_exc = error_cls(http_status, detail)
    else:
        turn.parent_notify_status = "queued"
        turn.parent_notify_message_id = message_id
        turn.parent_notify_error = None
        turn.parent_notified_at = utc_now()
    await service._save()
    if raise_on_error and failure_exc is not None:
        raise failure_exc


async def retire_collected_turn_notification(
    service: Any,
    record: Subagent,
    turn: SubagentTurn,
    *,
    direct_result_poll: bool = False,
) -> bool:
    """Retire an unsent parent notification when the caller collects a terminal turn."""
    if not record.parent_tab_id or not direct_result_poll:
        return False
    async with service._keyed(f"notify:{turn.turn_id}"):
        if turn.parent_notify_status not in {"pending", "queued"}:
            return False
        if turn.parent_notify_status == "pending":
            turn.parent_notify_status = "skipped"
            turn.parent_notify_error = None
            return True
        if await retire_unsent_subagent_notification(
            record.parent_tab_id,
            message_id=turn.parent_notify_message_id,
            subagent_id=record.id,
            turn_id=turn.turn_id,
        ):
            turn.parent_notify_status = "skipped"
            turn.parent_notify_message_id = None
            turn.parent_notify_error = None
            return True
        return False


def apply_parent_notification_terminal(
    subagents: Iterable[Subagent],
    message_id: str,
    state: str,
    error: Optional[str] = None,
) -> bool:
    """Apply terminal inbox state to all subagent turns sharing ``message_id``."""
    if state not in {"completed", "failed", "cancelled"}:
        return False
    matched = False
    for record in list(subagents):
        for turn in record.turns:
            if turn.parent_notify_message_id == message_id:
                matched = True
                if state == "completed":
                    turn.parent_notify_status = "delivered"
                    turn.parent_notify_error = None
                elif state == "cancelled":
                    turn.parent_notify_status = "skipped"
                    turn.parent_notify_error = None
                else:
                    turn.parent_notify_status = "failed"
                    turn.parent_notify_error = error or "Parent notification failed"
    return matched


async def retire_unsent_subagent_notification(
    parent_tab_id: Optional[str],
    *,
    message_id: Optional[str],
    subagent_id: str,
    turn_id: str,
) -> bool:
    """Retire an unsent auto-notification from ChatMessageInbox if still queued/waiting."""
    if not parent_tab_id:
        return False
    try:
        from ..api.routes.agent_stream import messages as messages_module

        inbox = getattr(messages_module, "_inbox", None)
        if inbox is None or getattr(inbox, "_closing", False):
            return False
        return bool(
            await inbox.retire_subagent_result(
                parent_tab_id,
                message_id=message_id,
                subagent_id=subagent_id,
                turn_id=turn_id,
            )
        )
    except Exception:
        return False


async def default_is_tab_busy(tab_id: str) -> bool:
    """Read-only probe of whether a native parent Chat currently has a turn in flight."""
    from ..api import agent_stream

    session = agent_stream._terminal_tab_stream_session(tab_id)
    manager = agent_stream._tab_tailer_manager
    if session is None or manager is None:
        return False
    tailer = manager.get_tailer(session.id)
    if tailer is None or tailer.native_transport is None:
        return False
    return await manager.turn_in_flight(session)


def has_running_hub_subagents(tab_id: str) -> bool:
    """Side-effect-free check for live Hub subagents owned by ``tab_id``."""
    if not tab_id:
        return False
    from . import subagents as subagents_module

    service = subagents_module._service
    if service is None:
        return False
    return bool(service.has_running_for_parent(tab_id))


def parent_has_outstanding_subagent_work(tab_id: str) -> bool:
    """Include result delivery after the child turn ends or its tab closes."""
    from . import subagents as subagents_module

    service = subagents_module._service
    if not tab_id or service is None or service._shutting_down:
        return False
    if service.has_running_for_parent(tab_id):
        return True
    from ..api.routes.agent_stream import messages

    inbox = messages._inbox
    for record in service._subagents.values():
        if record.parent_tab_id != tab_id:
            continue
        for turn in record.turns:
            if turn.parent_notify_status == "pending":
                return True
            if turn.parent_notify_status == "queued" and inbox is not None:
                # Inbox completion and the child projection are separate commits.
                receipt = inbox.messages.get(turn.parent_notify_message_id or "")
                if (
                    receipt
                    and receipt.tab_id == tab_id
                    and receipt.kind == "subagent_result"
                    and receipt.state in {"queued", "waiting", "dispatching", "accepted"}
                ):
                    return True
    return False


def extract_subagent_envelope_entries(item: Any) -> List[Dict[str, Any]]:
    """Return the normalized subagent_results list from a ChatMessageEnvelope."""
    hub_meta = (item.turn_metadata or {}).get("hub_message") or {}
    results = [dict(e) for e in (hub_meta.get("subagent_results") or []) if isinstance(e, dict)]
    if results:
        for entry in results:
            if not entry.get("fingerprint") and entry.get("call_id") == item.call_id:
                entry["fingerprint"] = item.fingerprint
        return results
    return [
        {
            "subagent_id": hub_meta.get("subagent_id"),
            "subagent_name": str(hub_meta.get("actor") or "").removeprefix("Sub-agent: "),
            "subagent_turn_id": hub_meta.get("subagent_turn_id"),
            "source_tab_id": item.source_tab_id,
            "call_id": item.call_id,
            "fingerprint": item.fingerprint,
            "label": item.label,
            "message": item.message,
        }
    ]


def build_subagent_envelope_update(
    item: Any, results: List[Dict[str, Any]]
) -> Tuple[str, str, str, Dict[str, Any]]:
    """Build combined message, label, actor, and turn_metadata for a subagent batch."""
    combined_message, combined_label = format_coalesced_subagent_wakeup(results)
    last = results[-1]
    hub_meta = dict((item.turn_metadata or {}).get("hub_message") or {})
    actor = (
        f"Sub-agent: {last.get('subagent_name') or last.get('subagent_id')}"
        if len(results) == 1
        else f"Sub-agents ({len(results)})"
    )
    hub_meta.update(
        {
            "message_id": item.message_id,
            "actor": actor,
            "source_tab_id": last.get("source_tab_id"),
            "subagent_id": last.get("subagent_id"),
            "subagent_turn_id": last.get("subagent_turn_id"),
            "subagent_results": results,
        }
    )
    turn_metadata = {
        **(item.turn_metadata or {}),
        "origin": "hub_message",
        "hub_message": hub_meta,
    }
    return combined_message, combined_label, actor, turn_metadata


def merge_subagent_envelope_entries(
    existing_results: Iterable[Dict[str, Any]],
    incoming_entries: Iterable[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], bool]:
    """Merge incoming sub-agent result entries into an existing batch without duplicates."""
    merged = [dict(e) for e in existing_results if isinstance(e, dict)]
    changed = False
    for raw in incoming_entries:
        if not isinstance(raw, dict):
            continue
        entry = dict(raw)
        sub_id = entry.get("subagent_id")
        turn_id = entry.get("subagent_turn_id")
        same_turn = bool(sub_id and turn_id) and any(
            prev.get("subagent_id") == sub_id and prev.get("subagent_turn_id") == turn_id
            for prev in merged
        )
        if same_turn:
            continue
        replaced = False
        if sub_id:
            for idx, prev in enumerate(merged):
                if prev.get("subagent_id") == sub_id:
                    merged[idx] = entry
                    replaced = True
                    break
        if not replaced:
            merged.append(entry)
        changed = True
    return merged, changed


def has_other_active_subagents(
    parent_tab_id: str, *, exclude_subagent_ids: Optional[Set[str]] = None
) -> bool:
    """Return True if another auto-notifying sibling sub-agent is still running or pending."""
    if not parent_tab_id:
        return False
    from . import subagents as subagents_module

    service = subagents_module._service
    if service is None or service._shutting_down:
        return False
    excluded = exclude_subagent_ids or set()
    for record in list(service._subagents.values()):
        if record.parent_tab_id != parent_tab_id or record.id in excluded:
            continue
        for turn in record.turns:
            if turn.notify_parent == "never":
                continue
            if (
                not record.closed
                and turn.status == SubagentTurnStatus.RUNNING
                and turn.turn_id in service._tasks
            ):
                return True
            if turn.caller_collected_at is None and turn.parent_notify_status == "pending":
                return True
    return False


def repoint_subagent_notification(old_message_id: str, new_message_id: str) -> bool:
    """Re-point queued sub-agent turn tracking when envelopes coalesce before dispatch."""
    if not old_message_id or not new_message_id or old_message_id == new_message_id:
        return False
    from . import subagents as subagents_module

    service = subagents_module._service
    if service is None or service._shutting_down:
        return False
    changed = False
    for record in list(service._subagents.values()):
        for turn in record.turns:
            if (
                turn.parent_notify_message_id == old_message_id
                and turn.parent_notify_status == "queued"
            ):
                turn.parent_notify_message_id = new_message_id
                changed = True
    return changed


def active_parent_wait_by_tab() -> Dict[str, Tuple[str, datetime]]:
    """Read-only map of parent tabs waiting on auto-notifying Hub subagents."""
    from . import subagents as subagents_module

    service = subagents_module._service
    if service is None or service._shutting_down:
        return {}
    running_counts: Dict[str, int] = {}
    running_since: Dict[str, datetime] = {}
    pending_since: Dict[str, datetime] = {}
    for record in list(service._subagents.values()):
        parent_tab_id = record.parent_tab_id
        if not parent_tab_id:
            continue
        for turn in record.turns:
            if turn.notify_parent == "never":
                continue
            if (
                not record.closed
                and turn.status == SubagentTurnStatus.RUNNING
                and turn.turn_id in service._tasks
            ):
                running_counts[parent_tab_id] = running_counts.get(parent_tab_id, 0) + 1
                prev = running_since.get(parent_tab_id)
                if prev is None or turn.started_at.timestamp() < prev.timestamp():
                    running_since[parent_tab_id] = turn.started_at
            elif turn.parent_notify_status == "pending" and turn.caller_collected_at is None:
                stamp = turn.completed_at or turn.started_at
                prev = pending_since.get(parent_tab_id)
                if prev is None or stamp.timestamp() < prev.timestamp():
                    pending_since[parent_tab_id] = stamp

    result: Dict[str, Tuple[str, datetime]] = {}
    for tab_id, count in running_counts.items():
        noun = "sub-agent" if count == 1 else "sub-agents"
        result[tab_id] = (f"Waiting on {count} {noun}", running_since[tab_id])
    for tab_id, stamp in pending_since.items():
        if tab_id not in result:
            result[tab_id] = ("Delivering sub-agent result", stamp)
    return result


async def default_notify_parent_tab(
    parent_tab_id: str,
    *,
    subagent_id: str,
    subagent_name: str,
    turn_id: str,
    source_tab_id: Optional[str],
    call_id: str,
    message: str,
    label: str,
    status: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    summary: Optional[str] = None,
) -> str:
    """Validate an active native parent Chat and enqueue a subagent-result wakeup."""
    from ..api import agent_stream
    from ..api.routes.agent_stream import messages
    from . import ttyd_manager
    from .subagents import SubagentError

    parent = ttyd_manager.get_tab(parent_tab_id)
    if parent is None:
        raise SubagentError(404, "Parent Chat no longer exists")
    if parent.archived:
        raise SubagentError(409, "Parent Chat is archived")
    session = agent_stream._terminal_tab_stream_session(parent_tab_id)
    if (
        parent.session_kind != SessionKind.CHAT
        or session is None
        or not agent_stream._is_chat_native(session)
    ):
        raise SubagentError(409, "Parent tab is not a native Chat")
    extra = {
        key: value
        for key, value in (
            ("status", status),
            ("provider", provider),
            ("model", model),
            ("summary", summary),
        )
        if value is not None
    }
    receipt = await messages.get_inbox().enqueue_subagent_result(
        parent_tab_id,
        subagent_id=subagent_id,
        subagent_name=subagent_name,
        turn_id=turn_id,
        source_tab_id=source_tab_id,
        call_id=call_id,
        message=message,
        label=label,
        **extra,
    )
    return receipt.message_id
