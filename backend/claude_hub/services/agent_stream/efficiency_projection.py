"""Indexed SQLite projection for efficiency hydration.

Reads only the bounded event subset required to reconstruct an
``EfficiencySnapshot`` using the existing ``stream_kind(name, kind, sequence)``
and ``stream_turn(name, turn_id, sequence)`` indexes — avoiding both
``read_conversation_tail`` (which strips ordinary tool calls) and multi-turn
decompression of large ``tool_call_completed`` JSON blobs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from ...models import AgentStreamEvent, AgentStreamEventType
from ..local_storage import unpack

_BOUNDARY_TURN_LIMIT = 10
_TAIL_TOOL_LIMIT = 40
_STATUS_SCAN_LIMIT = 500
_INFLIGHT_STATUS_LIMIT = 200
_APPROVAL_LIMIT = 20

_RELEVANT_STATUS_KINDS = frozenset(
    {
        "context_condensed",
        "context_compacted",
        "compact_boundary",
        "compacted",
        "queued",
        "retrying",
        "queue/status",
        "provider/reconnecting",
    }
)


@dataclass(frozen=True)
class EfficiencyProjection:
    """Bounded efficiency hydration payload read from indexed SQLite rows."""

    events: Tuple[AgentStreamEvent, ...] = ()
    tool_starts_by_turn: Mapping[str, int] = field(default_factory=dict)


def _strip_bulky_tool_payload(raw_event: Dict[str, Any]) -> Dict[str, Any]:
    """Keep only timing/identity keys from tool events so validation stays O(1)."""
    payload = raw_event.get("payload")
    if not isinstance(payload, dict):
        return raw_event
    slim_payload: Dict[str, Any] = {}
    for key in ("subagent_thread", "tool_call_id", "name", "status", "step_id"):
        if key in payload:
            slim_payload[key] = payload[key]
    return {**raw_event, "payload": slim_payload}


def _has_valid_positive_int(mapping: Mapping[str, Any], key: str) -> bool:
    val = mapping.get(key)
    return isinstance(val, int) and not isinstance(val, bool) and val > 0


def _has_valid_nonneg_int(mapping: Mapping[str, Any], key: str) -> bool:
    val = mapping.get(key)
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _has_valid_positive_number(mapping: Mapping[str, Any], key: str) -> bool:
    val = mapping.get(key)
    return isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0


def _count_turn_tool_starts(
    db: Any,
    stream_id: int,
    turn_id: str,
    start_seq: Optional[int],
    end_seq: int,
    started_sequences: List[int],
) -> int:
    """Pure-index tool_call_started count without decompressing row bodies."""
    if start_seq is not None and start_seq < end_seq:
        has_interleaved_start = any(start_seq < seq < end_seq for seq in started_sequences)
        if not has_interleaved_start:
            # Covering index query on stream_kind(name, kind, sequence).
            row = db.execute(
                "SELECT count(*) FROM stream_events "
                "WHERE name=? AND kind='tool_call_started' AND sequence>? AND sequence<?",
                (stream_id, start_seq, end_seq),
            ).fetchone()
            return int(row[0]) if row is not None else 0
    row = db.execute(
        "SELECT count(*) FROM stream_events "
        "WHERE name=? AND kind='tool_call_started' AND turn_id=?",
        (stream_id, turn_id),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def read_efficiency_projection_sync(
    db: Any,
    stream_id: int,
    dictionary: bytes,
) -> EfficiencyProjection:
    """Read a bounded, index-backed efficiency projection inside an active DB snapshot."""
    if stream_id < 0:
        return EfficiencyProjection()

    # 1. Last 10 turn_started + last 10 turn_completed via stream_kind UNION ALL.
    boundary_rows = db.execute(
        "SELECT sequence, body FROM ("
        "  SELECT sequence, body FROM stream_events "
        "  WHERE name=? AND kind='turn_started' "
        "  ORDER BY sequence DESC LIMIT ?"
        ") "
        "UNION ALL "
        "SELECT sequence, body FROM ("
        "  SELECT sequence, body FROM stream_events "
        "  WHERE name=? AND kind='turn_completed' "
        "  ORDER BY sequence DESC LIMIT ?"
        ") "
        "ORDER BY sequence ASC",
        (stream_id, _BOUNDARY_TURN_LIMIT, stream_id, _BOUNDARY_TURN_LIMIT),
    ).fetchall()

    events_by_seq: Dict[int, AgentStreamEvent] = {}
    turn_starts: List[AgentStreamEvent] = []
    turn_completes: List[AgentStreamEvent] = []
    start_seq_by_turn: Dict[str, int] = {}

    for seq, body in boundary_rows:
        try:
            event = AgentStreamEvent.model_validate(unpack(body, dictionary))
        except (ValueError, KeyError, OSError):
            continue
        events_by_seq[int(seq)] = event
        if event.type == AgentStreamEventType.TURN_STARTED:
            turn_starts.append(event)
            if event.turn_id:
                start_seq_by_turn[event.turn_id] = event.stream_sequence
        elif event.type == AgentStreamEventType.TURN_COMPLETED:
            turn_completes.append(event)

    last_started = turn_starts[-1] if turn_starts else None
    last_completed = turn_completes[-1] if turn_completes else None
    turn_in_flight = last_started is not None and (
        last_completed is None or last_started.stream_sequence > last_completed.stream_sequence
    )

    last_usage = (
        last_completed.payload.get("usage")
        if last_completed is not None and isinstance(last_completed.payload.get("usage"), Mapping)
        else None
    )
    has_persisted_compaction = bool(
        last_usage is not None and _has_valid_nonneg_int(last_usage, "effective_compaction_count")
    )
    has_persisted_ttft = bool(
        last_usage is not None and _has_valid_positive_number(last_usage, "recent_step_ttft_ms")
    )

    # Identify sequence bounds for the single latest turn (active or completed).
    latest_turn_start_seq: Optional[int] = None
    latest_turn_end_seq: Optional[int] = None
    if turn_in_flight and last_started is not None:
        latest_turn_start_seq = last_started.stream_sequence
    elif last_completed is not None:
        latest_turn_end_seq = last_completed.stream_sequence
        if last_completed.turn_id and last_completed.turn_id in start_seq_by_turn:
            latest_turn_start_seq = start_seq_by_turn[last_completed.turn_id]
        else:
            preceding = [
                ev.stream_sequence
                for ev in turn_starts
                if ev.stream_sequence < last_completed.stream_sequence
            ]
            latest_turn_start_seq = preceding[-1] if preceding else None

    # 2. Read status rows using stream_kind(name, kind, sequence).
    #    Skip historical status scan when effective_compaction_count is already persisted.
    if has_persisted_compaction and not turn_in_flight and has_persisted_ttft:
        assert last_completed is not None
        status_rows = db.execute(
            "SELECT sequence, body FROM stream_events "
            "WHERE name=? AND kind='status' AND sequence>? "
            "ORDER BY sequence DESC LIMIT ?",
            (stream_id, last_completed.stream_sequence, _INFLIGHT_STATUS_LIMIT),
        ).fetchall()
    elif has_persisted_compaction:
        assert last_completed is not None
        floor_seq = (
            latest_turn_start_seq
            if latest_turn_start_seq is not None
            else last_completed.stream_sequence
        )
        status_rows = db.execute(
            "SELECT sequence, body FROM stream_events "
            "WHERE name=? AND kind='status' AND sequence>=? "
            "ORDER BY sequence DESC LIMIT ?",
            (stream_id, floor_seq, _INFLIGHT_STATUS_LIMIT),
        ).fetchall()
    else:
        status_rows = db.execute(
            "SELECT sequence, body FROM stream_events "
            "WHERE name=? AND kind='status' "
            "ORDER BY sequence DESC LIMIT ?",
            (stream_id, _STATUS_SCAN_LIMIT),
        ).fetchall()

    for seq, body in status_rows:
        seq_int = int(seq)
        if seq_int in events_by_seq:
            continue
        try:
            raw = unpack(body, dictionary)
        except (ValueError, KeyError, OSError):
            continue
        if not isinstance(raw, dict):
            continue
        payload = raw.get("payload")
        pstatus = (
            str(payload.get("provider_status") or "").strip().lower()
            if isinstance(payload, dict)
            else ""
        )
        if pstatus not in _RELEVANT_STATUS_KINDS:
            continue
        try:
            events_by_seq[seq_int] = AgentStreamEvent.model_validate(raw)
        except (ValueError, KeyError):
            continue

    # 3. Bounded tail tools & approvals for ONLY the latest turn when needed for
    #    latency fallback or an active turn. Never decompress multi-turn tool bodies.
    need_tail_tools = turn_in_flight or (last_completed is not None and not has_persisted_ttft)
    if need_tail_tools and latest_turn_start_seq is not None:
        if latest_turn_end_seq is not None:
            tool_rows = db.execute(
                "SELECT sequence, body FROM ("
                "  SELECT sequence, body FROM stream_events "
                "  WHERE name=? AND kind='tool_call_started' AND sequence>=? AND sequence<=? "
                "  ORDER BY sequence DESC LIMIT ?"
                ") "
                "UNION ALL "
                "SELECT sequence, body FROM ("
                "  SELECT sequence, body FROM stream_events "
                "  WHERE name=? AND kind='tool_call_completed' AND sequence>=? AND sequence<=? "
                "  ORDER BY sequence DESC LIMIT ?"
                ") "
                "UNION ALL "
                "SELECT sequence, body FROM ("
                "  SELECT sequence, body FROM stream_events "
                "  WHERE name=? AND kind='approval_required' AND sequence>=? AND sequence<=? "
                "  ORDER BY sequence DESC LIMIT ?"
                ") "
                "UNION ALL "
                "SELECT sequence, body FROM ("
                "  SELECT sequence, body FROM stream_events "
                "  WHERE name=? AND kind='approval_resolved' AND sequence>=? AND sequence<=? "
                "  ORDER BY sequence DESC LIMIT ?"
                ") "
                "ORDER BY sequence ASC",
                (
                    stream_id,
                    latest_turn_start_seq,
                    latest_turn_end_seq,
                    _TAIL_TOOL_LIMIT,
                    stream_id,
                    latest_turn_start_seq,
                    latest_turn_end_seq,
                    _TAIL_TOOL_LIMIT,
                    stream_id,
                    latest_turn_start_seq,
                    latest_turn_end_seq,
                    _APPROVAL_LIMIT,
                    stream_id,
                    latest_turn_start_seq,
                    latest_turn_end_seq,
                    _APPROVAL_LIMIT,
                ),
            ).fetchall()
        else:
            tool_rows = db.execute(
                "SELECT sequence, body FROM ("
                "  SELECT sequence, body FROM stream_events "
                "  WHERE name=? AND kind='tool_call_started' AND sequence>=? "
                "  ORDER BY sequence DESC LIMIT ?"
                ") "
                "UNION ALL "
                "SELECT sequence, body FROM ("
                "  SELECT sequence, body FROM stream_events "
                "  WHERE name=? AND kind='tool_call_completed' AND sequence>=? "
                "  ORDER BY sequence DESC LIMIT ?"
                ") "
                "UNION ALL "
                "SELECT sequence, body FROM ("
                "  SELECT sequence, body FROM stream_events "
                "  WHERE name=? AND kind='approval_required' AND sequence>=? "
                "  ORDER BY sequence DESC LIMIT ?"
                ") "
                "UNION ALL "
                "SELECT sequence, body FROM ("
                "  SELECT sequence, body FROM stream_events "
                "  WHERE name=? AND kind='approval_resolved' AND sequence>=? "
                "  ORDER BY sequence DESC LIMIT ?"
                ") "
                "ORDER BY sequence ASC",
                (
                    stream_id,
                    latest_turn_start_seq,
                    _TAIL_TOOL_LIMIT,
                    stream_id,
                    latest_turn_start_seq,
                    _TAIL_TOOL_LIMIT,
                    stream_id,
                    latest_turn_start_seq,
                    _APPROVAL_LIMIT,
                    stream_id,
                    latest_turn_start_seq,
                    _APPROVAL_LIMIT,
                ),
            ).fetchall()

        for seq, body in tool_rows:
            seq_int = int(seq)
            if seq_int in events_by_seq:
                continue
            try:
                raw = unpack(body, dictionary)
                if isinstance(raw, dict):
                    raw = _strip_bulky_tool_payload(raw)
                events_by_seq[seq_int] = AgentStreamEvent.model_validate(raw)
            except (ValueError, KeyError, OSError):
                continue

    # 4. Pure-index tool_call_started count(*) for turns lacking last_call_input_tokens
    #    (or lacking recent_step_ttft_ms so hydration never mistakes multi-tool wall time
    #    for a 1-step LLM wait).
    started_sequences = [ev.stream_sequence for ev in turn_starts]
    tool_starts_by_turn: Dict[str, int] = {}
    turns_needing_count: Set[str] = set()
    for comp in turn_completes:
        if not comp.turn_id:
            continue
        usage = comp.payload.get("usage")
        needs_watermark_count = not (
            isinstance(usage, Mapping) and _has_valid_positive_int(usage, "last_call_input_tokens")
        )
        needs_ttft_count = not (
            isinstance(usage, Mapping) and _has_valid_positive_number(usage, "recent_step_ttft_ms")
        )
        if needs_watermark_count or needs_ttft_count:
            turns_needing_count.add(comp.turn_id)

    for comp in turn_completes:
        if not comp.turn_id or comp.turn_id not in turns_needing_count:
            continue
        if comp.turn_id in tool_starts_by_turn:
            continue
        tool_starts_by_turn[comp.turn_id] = _count_turn_tool_starts(
            db,
            stream_id,
            comp.turn_id,
            start_seq_by_turn.get(comp.turn_id),
            comp.stream_sequence,
            started_sequences,
        )

    ordered_events = tuple(events_by_seq[seq] for seq in sorted(events_by_seq))
    return EfficiencyProjection(
        events=ordered_events,
        tool_starts_by_turn=tool_starts_by_turn,
    )
