"""Condense a Chat's recent stream events into a short text digest for the voice companion."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from ...models.agent_stream import AgentStreamEvent, AgentStreamEventType

_TOOL_HINT_KEYS = ("description", "command", "file_path", "path", "pattern", "url", "prompt")


@dataclass
class ActivitySnapshot:
    digest: str
    running: bool
    last_turn_id: Optional[str] = None
    last_turn_status: Optional[str] = None
    last_sequence: int = -1
    cursor_anchor: Optional[str] = None
    history_reset: bool = False


def event_anchor(event: AgentStreamEvent) -> str:
    """Identify the actual event at a cursor, even when editing reuses its sequence."""
    return hashlib.sha256(event.model_dump_json().encode("utf-8")).hexdigest()


def _clip(text: str, limit: int, *, tail: bool = False) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return "…" + text[-limit:] if tail else text[:limit] + "…"


def _tool_hint(args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    for key in _TOOL_HINT_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return _clip(value, 120)
    return ""


class _Turn:
    def __init__(self, turn_id: Optional[str]) -> None:
        self.turn_id = turn_id
        self.request = ""
        self.lines: List[str] = []
        self.texts: Dict[str, str] = {}
        self.order: List[str] = []
        self.status: Optional[str] = None

    def add_text(self, key: str, text: str) -> None:
        if key not in self.texts:
            self.texts[key] = ""
            self.order.append(key)
            self.lines.append(f"\0{key}")
        self.texts[key] += text

    def render(self, text_limit: int, max_tools: int = 8, max_texts: int = 4) -> str:
        """Keep the newest agent messages and tool steps, in their original order."""
        steps: List[tuple[bool, str]] = []
        for line in self.lines:
            if line.startswith("\0"):
                text = self.texts.get(line[1:], "").strip()
                if text:
                    steps.append((True, f"Agent said: {_clip(text, text_limit, tail=True)}"))
            else:
                steps.append((False, line))
        keep_texts = sum(1 for is_text, _ in steps if is_text) - max_texts
        keep_tools = sum(1 for is_text, _ in steps if not is_text) - max_tools
        kept: List[str] = []
        omitted = 0
        for is_text, line in steps:
            if is_text and keep_texts > 0:
                keep_texts -= 1
                omitted += 1
            elif not is_text and keep_tools > 0:
                keep_tools -= 1
                omitted += 1
            else:
                kept.append(line)
        out = [f"User request: {_clip(self.request, 400)}" if self.request else "Turn:"]
        if omitted:
            out.append(f"({omitted} earlier steps omitted)")
        out.extend(kept)
        out.append(f"Turn result: {self.status}" if self.status else "Turn is still running.")
        return "\n".join(out)


def read_tail_events(path: Path, max_bytes: int = 768 * 1024) -> List[AgentStreamEvent]:
    """Read the newest events of a JSONL stream without scanning the whole file."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            data = handle.read()
    except OSError:
        return []
    lines = data.split(b"\n")
    if size > max_bytes:
        lines = lines[1:]
    events: List[AgentStreamEvent] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            events.append(AgentStreamEvent.model_validate(json.loads(line)))
        except ValueError:
            continue
    return events


def summarize_events(
    events: Iterable[AgentStreamEvent], *, max_turns: int = 5, max_chars: int = 7000
) -> ActivitySnapshot:
    turns: List[_Turn] = []
    by_id: Dict[str, _Turn] = {}
    last_sequence = -1

    def turn_for(event: AgentStreamEvent) -> _Turn:
        key = event.turn_id or ""
        turn = by_id.get(key)
        if turn is None:
            turn = _Turn(event.turn_id)
            by_id[key] = turn
            turns.append(turn)
        return turn

    for event in events:
        last_sequence = max(last_sequence, event.stream_sequence)
        payload = event.payload or {}
        kind = event.type
        if (
            kind == AgentStreamEventType.THINKING_DELTA
            or payload.get("subagent_thread")
            or payload.get("plan")
        ):
            continue
        turn = turn_for(event)
        if kind == AgentStreamEventType.TURN_STARTED:
            turn.request = str(payload.get("summary") or "")
        elif kind == AgentStreamEventType.TEXT_DELTA:
            key = event.message_id
            if key is None:
                # Unidentified deltas belong to the same message until another step intervenes.
                last = turn.lines[-1] if turn.lines else ""
                key = last[1:] if last.startswith("\0") else f"anon-{len(turn.lines)}"
            turn.add_text(key, str(payload.get("text") or ""))
        elif kind == AgentStreamEventType.TOOL_CALL_STARTED:
            hint = _tool_hint(payload.get("args"))
            turn.lines.append(
                f"Tool {payload.get('name') or 'tool'}" + (f": {hint}" if hint else "")
            )
        elif kind == AgentStreamEventType.TOOL_CALL_COMPLETED:
            if payload.get("status") not in (None, "completed"):
                turn.lines.append(f"  -> tool {payload.get('status')}")
        elif kind == AgentStreamEventType.APPROVAL_REQUIRED:
            turn.lines.append("Waiting for the user's approval in the Chat.")
        elif kind == AgentStreamEventType.ERROR:
            turn.lines.append(f"Error: {_clip(str(payload.get('message') or payload), 200)}")
            # The Chat UI also treats an error as the end of its turn.
            turn.status = turn.status or "error"
        elif kind == AgentStreamEventType.TURN_COMPLETED:
            turn.status = str(payload.get("status") or "completed")
            final = (
                payload.get("final_text") or payload.get("summary") or payload.get("assistant_text")
            )
            if isinstance(final, str) and final.strip() and final not in turn.texts.values():
                turn.add_text("completion", final)

    recent = [turn for turn in turns if turn.request or turn.lines or turn.status][-max_turns:]
    rendered: List[str] = []
    budget = max_chars
    for index, turn in enumerate(reversed(recent)):
        block = turn.render(800 if index == 0 else 400)
        if len(block) > budget and rendered:
            break
        rendered.append(block[:budget])
        budget -= len(block)
    latest = recent[-1] if recent else None
    return ActivitySnapshot(
        digest="\n\n".join(reversed(rendered)) or "The Chat has no activity yet.",
        running=bool(latest and latest.status is None and latest.turn_id),
        last_turn_id=latest.turn_id if latest else None,
        last_turn_status=latest.status if latest else None,
        last_sequence=last_sequence,
    )


def summarize_event_batch(
    events: Iterable[AgentStreamEvent], *, max_chars: int = 12000
) -> ActivitySnapshot:
    """Summarize every relevant event in a caller-bounded catch-up page.

    Unlike the current-state digest, this does not discard older turns. Callers
    bound the event count and commit each page before advancing its cursor.
    Long individual fields are explicitly excerpted with source sequence IDs.
    """
    batch = list(events)
    lines: List[str] = []
    running = False
    turn_id: Optional[str] = None
    status: Optional[str] = None
    for event in batch:
        payload = event.payload or {}
        if payload.get("subagent_thread") or payload.get("plan"):
            continue
        kind = event.type
        text = ""
        if kind == AgentStreamEventType.TURN_STARTED:
            text = "User request: " + str(payload.get("summary") or "(not recorded)")
            running, turn_id, status = True, event.turn_id, None
        elif kind == AgentStreamEventType.TEXT_DELTA:
            text = "Agent text: " + str(payload.get("text") or "")
        elif kind == AgentStreamEventType.TURN_COMPLETED:
            status = str(payload.get("status") or "completed")
            running, turn_id = False, event.turn_id
            final = (
                payload.get("final_text") or payload.get("summary") or payload.get("assistant_text")
            )
            text = f"Turn result: {status}" + (f"; Agent conclusion: {final}" if final else "")
        elif kind == AgentStreamEventType.TOOL_CALL_STARTED:
            text = f"Tool {payload.get('name') or 'tool'}: {_tool_hint(payload.get('args'))}"
        elif kind == AgentStreamEventType.TOOL_CALL_COMPLETED:
            text = f"Tool result: {payload.get('status') or 'completed'}"
        elif kind == AgentStreamEventType.APPROVAL_REQUIRED:
            text = "Waiting for the user's approval in Chat."
        elif kind == AgentStreamEventType.ERROR:
            text = "Error: " + str(payload.get("message") or "unknown")
            running, turn_id, status = False, event.turn_id, "error"
        if text:
            if len(text) > 1600:
                text = text[:1600] + " [excerpt; read original stream event for the full text]"
            lines.append(
                f"[stream #{event.stream_sequence}; turn {event.turn_id or 'unknown'}] {text}"
            )
    if lines and max_chars > 0:
        kept: List[str] = []
        budget = max_chars
        omitted = False
        for line in reversed(lines):
            if len(line) > budget and kept:
                omitted = True
                break
            kept.append(line[:budget])
            budget -= len(line) + 1
        lines = list(reversed(kept))
        if omitted:
            lines.insert(
                0,
                "[Earlier worker steps in this batch omitted; use [[RECALL]] seq:N for full stream events.]",
            )
    return ActivitySnapshot(
        digest="\n".join(lines) or "No new visible worker activity in this page.",
        running=running,
        last_turn_id=turn_id,
        last_turn_status=status,
        last_sequence=max((event.stream_sequence for event in batch), default=-1),
    )
