"""Question/answer history projection from the shared durable SQLite indexes."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Optional

from ...models import (
    AgentStreamEvent,
    AgentStreamEventPage,
    AgentStreamEventType,
    AgentStreamHistoryDetail,
)
from ..local_storage import connection, storage_location, unpack

_PROCESS_TYPES = frozenset(
    {
        AgentStreamEventType.THINKING_DELTA,
        AgentStreamEventType.TOOL_CALL_STARTED,
        AgentStreamEventType.TOOL_CALL_COMPLETED,
    }
)
_SUBAGENT_LIFECYCLE_STATUSES = frozenset(
    {
        "active",
        "completed",
        "failed",
        "cancelled",
    }
)
_SUBAGENT_TOOL_NAMES = frozenset(
    {
        "Agent",
        "Task",
        "Fork",
        "spawnAgent",
        "spawn_agent",
        "sendInput",
        "sendMessage",
        "followupTask",
        "send_message",
        "followup_task",
        "SendMessage",
        "collabAgentToolCall",
        "Bash",
        "Shell",
        "exec_command",
        "exec",
    }
)
_SHELL_TOOL_NAMES = frozenset({"Bash", "Shell", "exec_command", "exec"})
_HUB_CLI_RE = re.compile(r"\bclaude-hub\b")
_HUB_AGENT_RUN_RE = re.compile(r"\bagent\s+(?:run|send)\b")
_CONTROL_TYPES = frozenset(
    {
        AgentStreamEventType.TURN_STARTED,
        AgentStreamEventType.TURN_COMPLETED,
        AgentStreamEventType.APPROVAL_REQUIRED,
        AgentStreamEventType.APPROVAL_RESOLVED,
        AgentStreamEventType.ERROR,
    }
)


_REPLAY_IDENTITY_TYPES = frozenset(
    {
        AgentStreamEventType.TOOL_CALL_STARTED,
        AgentStreamEventType.TOOL_CALL_COMPLETED,
        AgentStreamEventType.APPROVAL_REQUIRED,
        AgentStreamEventType.APPROVAL_RESOLVED,
    }
)


def replay_tool_identity(event: AgentStreamEvent) -> Optional[str]:
    if event.type not in _REPLAY_IDENTITY_TYPES:
        return None
    identity = event.payload.get("tool_call_id")
    if isinstance(identity, str) and identity:
        return identity
    return event.call_id if event.call_id else None


def _non_empty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _has_oneof_type(value: object) -> bool:
    if _non_empty_str(value):
        return True
    if not isinstance(value, dict) or len(value) != 1:
        return False
    only_key = next(iter(value))
    return isinstance(only_key, str) and bool(only_key.strip())


def _has_receiver_threads(args: Dict[str, object]) -> bool:
    for key in ("receiverThreadIds", "receiver_thread_ids"):
        receivers = args.get(key)
        if isinstance(receivers, list) and any(
            isinstance(item, str) and len(item) > 0 for item in receivers
        ):
            return True
    return False


def _is_subagent_delegation_tool(tool_name: object, args: object, *, has_subthread: bool) -> bool:
    if not isinstance(tool_name, str) or tool_name not in _SUBAGENT_TOOL_NAMES:
        return False
    if not isinstance(args, dict):
        return False
    if has_subthread:
        return (
            tool_name == "SendMessage"
            and _non_empty_str(args.get("agent_id"))
            and _non_empty_str(args.get("message"))
        )
    if tool_name in _SHELL_TOOL_NAMES:
        cmd = args.get("command") if isinstance(args.get("command"), str) else args.get("cmd")
        return (
            isinstance(cmd, str)
            and bool(_HUB_CLI_RE.search(cmd))
            and bool(_HUB_AGENT_RUN_RE.search(cmd))
        )
    if tool_name == "Agent":
        return _non_empty_str(args.get("prompt")) and (
            _non_empty_str(args.get("subagent_type")) or _non_empty_str(args.get("description"))
        )
    if tool_name == "Task":
        if _non_empty_str(args.get("prompt")):
            return _has_oneof_type(args.get("subagentType")) or _non_empty_str(args.get("agentId"))
        tasks = args.get("tasks")
        return (
            _non_empty_str(args.get("description"))
            and isinstance(tasks, list)
            and len(tasks) > 0
            and all(
                isinstance(item, dict)
                and _non_empty_str(item.get("prompt"))
                and _non_empty_str(item.get("subagent_name"))
                and _non_empty_str(item.get("subagent_type"))
                for item in tasks
            )
        )
    if tool_name == "Fork":
        return _non_empty_str(args.get("prompt")) and (
            _non_empty_str(args.get("agent_name"))
            or _non_empty_str(args.get("fork_from"))
            or _non_empty_str(args.get("workspace"))
            or isinstance(args.get("nested_spawn"), bool)
        )
    if tool_name in ("spawnAgent", "sendInput", "sendMessage", "followupTask"):
        return _non_empty_str(args.get("prompt")) and _has_receiver_threads(args)
    if tool_name == "spawn_agent":
        return (
            _non_empty_str(args.get("prompt"))
            or _non_empty_str(args.get("message"))
            or _non_empty_str(args.get("task_name"))
        ) and (
            _has_receiver_threads(args)
            or _non_empty_str(args.get("task_name"))
            or _non_empty_str(args.get("agentPath"))
            or _non_empty_str(args.get("agent_path"))
        )
    if tool_name in ("send_message", "followup_task"):
        target = args.get("target")
        return (_non_empty_str(args.get("prompt")) or _non_empty_str(args.get("message"))) and (
            _has_receiver_threads(args)
            or (_non_empty_str(target) and str(target).strip() not in ("main", "root", "/root"))
        )
    if tool_name == "SendMessage":
        agent_id = args.get("agent_id")
        return (
            _non_empty_str(agent_id)
            and str(agent_id).strip() not in ("main", "root")
            and _non_empty_str(args.get("message"))
        )
    return False


def conversation_event_visible(event: AgentStreamEvent) -> bool:
    """Keep legacy events intact when no stable turn identity exists."""
    if not event.turn_id:
        return True
    if event.type in _CONTROL_TYPES:
        return True
    if event.type == AgentStreamEventType.STATUS and (
        event.payload.get("provider_status") == "subagent_lifecycle"
        or event.payload.get("subagent_status") in _SUBAGENT_LIFECYCLE_STATUSES
    ):
        return True
    thread = event.payload.get("subagent_thread")
    has_subthread = isinstance(thread, str) and bool(thread.strip())
    if event.type in (
        AgentStreamEventType.TOOL_CALL_STARTED,
        AgentStreamEventType.TOOL_CALL_COMPLETED,
    ):
        return _is_subagent_delegation_tool(
            event.payload.get("name"),
            event.payload.get("args"),
            has_subthread=has_subthread,
        )
    if event.type in _PROCESS_TYPES:
        return False
    return not has_subthread


def _raw_payload_visible_in_conversation(
    kind: str, turn_id: Optional[str], raw_dict: object
) -> bool:
    """Fast dict-level equivalent of ``conversation_event_visible`` before Pydantic validation."""
    if not turn_id:
        return True
    if kind in {item.value for item in _CONTROL_TYPES}:
        return True
    payload = raw_dict.get("payload") if isinstance(raw_dict, dict) else None
    if not isinstance(payload, dict):
        payload = {}
    if kind == AgentStreamEventType.STATUS.value and (
        payload.get("provider_status") == "subagent_lifecycle"
        or payload.get("subagent_status") in _SUBAGENT_LIFECYCLE_STATUSES
    ):
        return True
    thread = payload.get("subagent_thread")
    has_subthread = isinstance(thread, str) and bool(thread.strip())
    if kind in (
        AgentStreamEventType.TOOL_CALL_STARTED.value,
        AgentStreamEventType.TOOL_CALL_COMPLETED.value,
    ):
        return _is_subagent_delegation_tool(
            payload.get("name"),
            payload.get("args"),
            has_subthread=has_subthread,
        )
    if kind in {item.value for item in _PROCESS_TYPES}:
        return False
    return not has_subthread


class ConversationHistoryIndex:
    """Project the durable SQLite index without a second in-memory event index."""

    # A backward page keeps consuming the oldest turn it touched so the reader
    # never lands mid-turn. That extension stays bounded: one pathological turn
    # must not turn a 200-event request into a whole-transcript response.
    _BACKWARD_TURN_OVERLAP_FACTOR = 2

    def reset(self) -> None:
        # Retained for callers that invalidate lifecycle projections. Reads use
        # a fresh SQLite snapshot, so no derived per-session cache needs repair.
        pass

    def conversation_page(self, path: Path, since: int, limit: int) -> AgentStreamEventPage:
        """Forward page: the events after ``since``, for live catch-up."""
        return self._conversation_slice(path, since=since, before=None, backward=False, limit=limit)

    def conversation_tail_page(
        self, path: Path, before: Optional[int], limit: int
    ) -> AgentStreamEventPage:
        """Backward page: the newest events below ``before`` (``None`` = the tail).

        Walking backwards from the tail is what makes a cold open of a long
        conversation one round trip instead of one per forward page, and it
        starts on the newest turn the reader actually wants to see.
        """
        return self._conversation_slice(path, since=-1, before=before, backward=True, limit=limit)

    def _conversation_slice(
        self, path: Path, *, since: int, before: Optional[int], backward: bool, limit: int
    ) -> AgentStreamEventPage:
        _, logical_name = storage_location(path)
        with connection(path) as db:
            db.execute("BEGIN")
            if not backward and since >= 0:
                has_newer = db.execute(
                    "SELECT 1 FROM streams s WHERE s.name=? AND EXISTS ("
                    "SELECT 1 FROM stream_events e WHERE e.name=s.id AND e.sequence>?)",
                    (logical_name, since),
                ).fetchone()
                if has_newer is None:
                    return AgentStreamEventPage(events=[], next_sequence=since, has_more=False)
            stream = db.execute(
                "SELECT id,dictionary FROM streams WHERE name=?", (logical_name,)
            ).fetchone()
            if stream is None:
                return AgentStreamEventPage(events=[], next_sequence=since, has_more=False)
            name, dictionary = stream
            # Descriptors cover a turn's whole range up to the newest state of
            # the stream, so a turn split across two backward pages keeps one
            # stable descriptor instead of retiring and refetching its detail.
            upper_bound = since
            if backward:
                upper_bound = int(
                    db.execute(
                        "SELECT coalesce(max(sequence),-1) FROM stream_events WHERE name=?",
                        (name,),
                    ).fetchone()[0]
                )
            if backward:
                query = (
                    "SELECT sequence,turn_id,visible,identity,kind,"
                    "CASE WHEN visible OR kind IN ('status','tool_call_started') THEN body END "
                    "FROM stream_events WHERE name=?"
                )
                args: tuple = (name,)
                if before is not None:
                    query += " AND sequence<?"
                    args = (name, before)
                query += " ORDER BY sequence DESC"
            else:
                query = (
                    "SELECT sequence,turn_id,visible,identity,kind,"
                    "CASE WHEN visible OR kind IN ('status','tool_call_started') THEN body END "
                    "FROM stream_events WHERE name=? AND sequence>? ORDER BY sequence"
                )
                args = (name, since)
            events: List[AgentStreamEvent] = []
            touched: Dict[str, None] = {}
            attributed: Dict[str, None] = {}
            checked_tool_starts: Dict[tuple[str, str], bool] = {}
            next_sequence = since
            has_more = False
            lowest_scanned: Optional[int] = None
            overlap_limit = limit * self._BACKWARD_TURN_OVERLAP_FACTOR
            for sequence, turn_id, visible, identity, kind, body in db.execute(query, args):
                tool_identity = identity if turn_id else None
                candidate: Optional[AgentStreamEvent] = None
                is_visible = bool(visible)
                if not is_visible and turn_id:
                    if kind == "status" and body is not None:
                        raw_dict = unpack(body, dictionary)
                        if _raw_payload_visible_in_conversation(kind, turn_id, raw_dict):
                            ev = AgentStreamEvent.model_validate(raw_dict)
                            if conversation_event_visible(ev):
                                candidate = ev
                                is_visible = True
                    elif kind == "tool_call_started" and body is not None:
                        raw_dict = unpack(body, dictionary)
                        if _raw_payload_visible_in_conversation(kind, turn_id, raw_dict):
                            ev = AgentStreamEvent.model_validate(raw_dict)
                            if conversation_event_visible(ev):
                                candidate = ev
                                is_visible = True
                        if tool_identity and not backward:
                            # Only an ascending scan sees a start before the
                            # completions it explains. Descending order would
                            # let a later start that reuses the same tool_call_id
                            # answer for an earlier completion, so a backward
                            # slice always resolves through the indexed lookup.
                            checked_tool_starts[(turn_id, tool_identity)] = is_visible
                    elif kind == "tool_call_completed" and tool_identity:
                        key = (turn_id, tool_identity)
                        start_visible = None if backward else checked_tool_starts.get(key)
                        if start_visible is None:
                            start_row = db.execute(
                                "SELECT visible,body FROM stream_events WHERE name=? AND turn_id=? AND identity=? AND kind='tool_call_started' AND sequence<? ORDER BY sequence DESC LIMIT 1",
                                (name, turn_id, tool_identity, sequence),
                            ).fetchone()
                            if start_row is None:
                                start_visible = False
                                row = db.execute(
                                    "SELECT body FROM stream_events WHERE name=? AND sequence=?",
                                    (name, sequence),
                                ).fetchone()
                                if row is not None and row[0] is not None:
                                    raw_dict = unpack(row[0], dictionary)
                                    if _raw_payload_visible_in_conversation(
                                        kind, turn_id, raw_dict
                                    ):
                                        comp_ev = AgentStreamEvent.model_validate(raw_dict)
                                        if conversation_event_visible(comp_ev):
                                            candidate = comp_ev
                                            is_visible = True
                            elif start_row[0]:
                                start_visible = True
                            elif start_row[1] is not None:
                                start_raw = unpack(start_row[1], dictionary)
                                if _raw_payload_visible_in_conversation(
                                    "tool_call_started", turn_id, start_raw
                                ):
                                    start_ev = AgentStreamEvent.model_validate(start_raw)
                                    start_visible = conversation_event_visible(start_ev)
                                else:
                                    start_visible = False
                            else:
                                start_visible = False
                            if not backward:
                                checked_tool_starts[key] = start_visible
                        if start_visible:
                            row = db.execute(
                                "SELECT body FROM stream_events WHERE name=? AND sequence=?",
                                (name, sequence),
                            ).fetchone()
                            if row is not None and row[0] is not None:
                                candidate = AgentStreamEvent.model_validate(
                                    unpack(row[0], dictionary)
                                )
                                is_visible = True
                elif (
                    is_visible
                    and kind == "tool_call_started"
                    and turn_id
                    and tool_identity
                    and not backward
                ):
                    checked_tool_starts[(turn_id, tool_identity)] = True
                if backward:
                    # Descending scan: once the page is full, keep consuming the
                    # oldest turn already in it so the reader never lands on a
                    # turn whose opening message arrived on the next page. The
                    # turn/attribution caps bound a run of invisible rows: without
                    # them a hidden-heavy tail would scan the whole stream.
                    if len(events) >= overlap_limit or (
                        len(events) >= limit and (turn_id is None or turn_id not in touched)
                    ):
                        has_more = True
                        break
                    if turn_id is not None and turn_id not in touched and len(touched) >= limit:
                        has_more = True
                        break
                    if (
                        tool_identity is not None
                        and tool_identity not in attributed
                        and len(attributed) >= limit
                    ):
                        has_more = True
                        break
                elif (
                    len(events) >= limit
                    or (turn_id is not None and turn_id not in touched and len(touched) >= limit)
                    or (
                        tool_identity is not None
                        and tool_identity not in attributed
                        and len(attributed) >= limit
                    )
                ):
                    has_more = True
                    break
                if is_visible:
                    events.append(
                        candidate
                        if candidate is not None
                        else AgentStreamEvent.model_validate(unpack(body, dictionary))
                    )
                if turn_id:
                    touched[turn_id] = None
                if tool_identity is not None:
                    attributed[tool_identity] = None
                next_sequence = sequence
                lowest_scanned = sequence
            details = []
            details_bound = upper_bound if backward else next_sequence
            touched_ids = list(touched)
            stats_by_turn: Dict[str, tuple[int, int, int, int]] = {}
            for offset in range(0, len(touched_ids), 500):
                chunk = touched_ids[offset : offset + 500]
                placeholders = ",".join("?" for _ in chunk)
                for row_turn_id, first, last, count, hidden in db.execute(
                    f"SELECT turn_id,min(sequence),max(sequence),count(*),sum(visible=0) FROM stream_events WHERE name=? AND sequence<=? AND turn_id IN ({placeholders}) GROUP BY turn_id",
                    (name, details_bound, *chunk),
                ):
                    stats_by_turn[str(row_turn_id)] = (first, last, count, hidden)
            for turn_id in touched_ids:
                stats = stats_by_turn.get(turn_id)
                if stats is not None and stats[3]:
                    details.append(
                        AgentStreamHistoryDetail(
                            turn_id=turn_id,
                            first_sequence=stats[0],
                            last_sequence=stats[1],
                            event_count=stats[2],
                        )
                    )
            if backward:
                # A descending scan reverses the list back into transcript order.
                events.reverse()
                return AgentStreamEventPage(
                    events=events,
                    next_sequence=upper_bound,
                    has_more=has_more,
                    has_older=has_more,
                    previous_sequence=(
                        lowest_scanned if has_more and lowest_scanned is not None else -1
                    ),
                    history_details=details,
                    attributed_tool_ids=list(attributed),
                )
            return AgentStreamEventPage(
                events=events,
                next_sequence=next_sequence,
                has_more=has_more,
                history_details=details,
                attributed_tool_ids=list(attributed),
            )
