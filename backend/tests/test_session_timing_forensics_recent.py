"""Tests for the upgraded forensic detectors behind the Execution Efficiency panel.

Each case pins one of the misses that made the panel report a healthy window while real
problems were firing:
  * MASO Code Mode single-call ``exec`` chains were excluded from the serial-step metric.
  * ``exec``-internal polling, ``data`` schema drift and embedded ``python -c`` retries.
  * Turns interrupted by a lost provider runtime / dropped stream never closed, so their
    sunk time was invisible.
  * Silent provider ``retrying`` stalls, inbox head-of-line blocking and fixed first-turn
    injection had no detector at all.
  * Recency: a long-fixed pattern must not outrank a fresh failure inside one window.
"""

from __future__ import annotations

import importlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from claude_hub.models import AgentStreamEvent, AgentStreamEventType, AgentType
from claude_hub.services.agent_stream.store import AgentStreamStore
from claude_hub.services.local_storage import pack, write_document
from claude_hub.services.session_timing import _STREAM_PARSED_CACHE
from claude_hub.services.session_timing_detectors import _host_local_tz
from claude_hub.services.session_timing_forensics import (
    analyze_forensic_insights_sync,
    render_insights_markdown,
)
from claude_hub.services.session_timing_rollup import (
    FORENSIC_DISTILL_VERSION,
    load_forensic_turns_cached,
)

STREAM = "terminal-tab-tab-recent"
TAB = "tab-recent"


def _ev(
    seq: int,
    base_dt: datetime,
    offset_ms: int,
    etype: AgentStreamEventType,
    *,
    agent_type: AgentType = AgentType.MASO,
    turn_id: str = "turn-1",
    call_id: str | None = None,
    payload: Dict[str, Any] | None = None,
) -> AgentStreamEvent:
    return AgentStreamEvent(
        stream_sequence=seq,
        session_id=STREAM,
        tab_id=TAB,
        agent_type=agent_type,
        type=etype,
        run_epoch=1,
        turn_id=turn_id,
        call_id=call_id,
        payload=payload or {},
        created_at=base_dt + timedelta(milliseconds=offset_ms),
    )


async def _append(store: AgentStreamStore, events: List[AgentStreamEvent]) -> None:
    for ev in events:
        await store.append(ev)


def _exec_start(seq: int, base: datetime, off: int, cid: str, code: str) -> AgentStreamEvent:
    return _ev(
        seq,
        base,
        off,
        AgentStreamEventType.TOOL_CALL_STARTED,
        call_id=cid,
        payload={"tool_call_id": cid, "name": "exec", "args": {"code": code}},
    )


def _completed(
    seq: int,
    base: datetime,
    off: int,
    cid: str,
    *,
    name: str = "exec",
    status: str = "completed",
    result: Any = "ok",
    agent_type: AgentType = AgentType.MASO,
    turn_id: str = "turn-1",
) -> AgentStreamEvent:
    return _ev(
        seq,
        base,
        off,
        AgentStreamEventType.TOOL_CALL_COMPLETED,
        agent_type=agent_type,
        turn_id=turn_id,
        call_id=cid,
        payload={"tool_call_id": cid, "name": name, "status": status, "result": result},
    )


@pytest.fixture()
def hub_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point Hub state at a private directory so the analysis reads only test data."""
    _STREAM_PARSED_CACHE.clear()
    home = tmp_path / "hub"
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(home))
    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(home / "workspaces"))
    wm_mod = importlib.import_module("claude_hub.services.workspace_manager")
    monkeypatch.setattr(wm_mod, "STATE_ROOT", home / "workspaces")
    return home


async def test_maso_single_call_exec_counts_as_serial_step(hub_home: Path) -> None:
    """A one-tool `exec` is one LLM round-trip and must count as a single-tool step."""
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 10, 4, 0, 0, tzinfo=timezone.utc)
    events: List[AgentStreamEvent] = [
        _ev(1, base, 0, AgentStreamEventType.TURN_STARTED, payload={"summary": "fix the bug"})
    ]
    seq = 2
    off = 1000
    for i in range(20):
        cid = f"c{i}"
        events.append(_exec_start(seq, base, off, cid, f"await tools.read_file({{path: 'f{i}'}});"))
        seq += 1
        events.append(_completed(seq, base, off + 5000, cid))
        seq += 1
        off += 60000  # 55s of LLM turnaround between single-tool steps
    events.append(
        _ev(
            seq,
            base,
            off + 20000,
            AgentStreamEventType.TURN_COMPLETED,
            payload={"status": "completed"},
        )
    )
    await _append(store, events)

    report = analyze_forensic_insights_sync(
        time_range="all", start_date="2026-12-10", end_date="2026-12-10", tz="UTC"
    )

    # Old behaviour excluded maso+exec outright and reported 0.
    assert report.kpis.maso_exec_calls == 20
    assert report.kpis.maso_exec_single_call_steps == 20
    assert report.kpis.serial_single_steps == 20
    assert report.kpis.serial_inter_step_wait_ms > 0
    # A pure Code Mode chain is priced by `batch-maso-exec-single-calls`; the residual this other
    # entry owns is zero, so it must not emit a 0-hit entry that outranks the real saving.
    assert report.kpis.serial_code_mode_steps == 20
    assert report.kpis.serial_residual_steps == 0
    ids = {p.id for p in report.playbooks}
    assert "batch-serial-tool-steps" not in ids
    assert "batch-maso-exec-single-calls" in ids

    maso_pb = next(p for p in report.playbooks if p.id == "batch-maso-exec-single-calls")
    assert maso_pb.provider_occurrences == {"maso": 20}
    assert maso_pb.active_24h_occurrences == 20

    markdown = render_insights_markdown(report)
    assert "Active 24h" in markdown
    assert "maso: 20 (20 in 24h)" in markdown
    assert "Recent Activity" in markdown


async def test_batched_exec_is_not_a_serial_step(hub_home: Path) -> None:
    """`Promise.all` inside one exec is a real batch and must not inflate the step count."""
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 10, 5, 0, 0, tzinfo=timezone.utc)
    code = (
        "const [a, b] = await Promise.all(["
        "tools.read_file({path: 'a'}), tools.read_file({path: 'b'})]);"
    )
    events: List[AgentStreamEvent] = [
        _ev(1, base, 0, AgentStreamEventType.TURN_STARTED, payload={"summary": "batch"}),
    ]
    seq = 2
    off = 1000
    for i in range(8):
        cid = f"b{i}"
        events.append(_exec_start(seq, base, off, cid, code))
        seq += 1
        events.append(_completed(seq, base, off + 20000, cid))
        seq += 1
        off += 21000
    events.append(
        _ev(
            seq,
            base,
            off + 20000,
            AgentStreamEventType.TURN_COMPLETED,
            payload={"status": "completed"},
        )
    )
    await _append(store, events)

    report = analyze_forensic_insights_sync(
        time_range="all", start_date="2026-12-10", end_date="2026-12-10", tz="UTC"
    )
    assert report.kpis.maso_exec_calls == 8
    assert report.kpis.maso_exec_single_call_steps == 0
    assert report.kpis.serial_single_steps == 0


async def test_exec_polling_and_payload_errors_are_classified(hub_home: Path) -> None:
    """Blocking polls inside exec and data/python payload errors are separate signals."""
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 10, 6, 0, 0, tzinfo=timezone.utc)
    poll_code = "await new Promise((r) => setTimeout(r, 45000)); return 'done';"
    bad_data = "each data entry must have a non-empty string key and string value"
    py_err = "SyntaxError: invalid syntax\npython -c 'print(1)'"
    events: List[AgentStreamEvent] = [
        _ev(1, base, 0, AgentStreamEventType.TURN_STARTED, payload={"summary": "poll"}),
        _exec_start(2, base, 1000, "p1", poll_code),
        _completed(3, base, 46000, "p1"),
        _exec_start(4, base, 47000, "p1b", poll_code),
        _completed(5, base, 92000, "p1b"),
        _exec_start(6, base, 93000, "p2", "await tools.run_command({command: 'x'});"),
        _completed(7, base, 94000, "p2", status="failed", result=bad_data),
        _exec_start(8, base, 95000, "p3", "await tools.run_command({command: 'y'});"),
        _completed(9, base, 96000, "p3", status="failed", result=py_err),
        _exec_start(10, base, 97000, "p4", "await tools.run_command({command: 'z'});"),
        _completed(11, base, 98000, "p4", status="failed", result=bad_data),
        _exec_start(12, base, 99000, "p5", "await tools.run_command({command: 'w'});"),
        _completed(13, base, 100000, "p5", status="failed", result=bad_data),
        _exec_start(14, base, 101000, "p6", "await tools.run_command({command: 'v'});"),
        _completed(15, base, 102000, "p6", status="failed", result=py_err),
        _ev(16, base, 110000, AgentStreamEventType.TURN_COMPLETED, payload={"status": "completed"}),
    ]
    await _append(store, events)

    report = analyze_forensic_insights_sync(
        time_range="all", start_date="2026-12-10", end_date="2026-12-10", tz="UTC"
    )
    assert report.kpis.maso_exec_polling_calls == 2
    assert report.kpis.maso_exec_polling_ms >= 90000
    assert report.exec_polling and report.exec_polling[0].pattern
    clusters = {c.cluster_id for c in report.failure_clusters}
    assert "maso_exec_data_schema" in clusters
    assert "maso_exec_embedded_python" in clusters
    assert report.kpis.maso_exec_payload_errors == 5
    ids = {p.id for p in report.playbooks}
    assert "replace-maso-exec-polling" in ids
    assert "fix-maso-exec-data-payloads" in ids


async def test_interrupted_turn_sunk_time_and_retry_stall(hub_home: Path) -> None:
    """Turns killed by a lost runtime never emit `turn_completed`; their cost must be reported."""
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 10, 7, 0, 0, tzinfo=timezone.utc)
    retry_text = "Reconnecting: The model is rate limited. Retrying automatically. (retry in 20s)"
    events: List[AgentStreamEvent] = []
    seq = 1
    # Three separate turns, each stuck ~12m in a lost runtime after a long silent retry.
    for i in range(3):
        tid = f"turn-{i}"
        start = base + timedelta(minutes=40 * i)
        events.append(
            _ev(
                seq,
                start,
                0,
                AgentStreamEventType.TURN_STARTED,
                turn_id=tid,
                payload={"summary": "long run"},
            )
        )
        seq += 1
        for off, retries in ((5000, 3), (335000, 5)):
            events.append(
                _ev(
                    seq,
                    start,
                    off,
                    AgentStreamEventType.STATUS,
                    turn_id=tid,
                    payload={
                        "provider_status": "retrying",
                        "text": retry_text,
                        "retry_count": retries,
                    },
                )
            )
            seq += 1
        events.append(
            _ev(
                seq,
                start,
                720000,
                AgentStreamEventType.ERROR,
                turn_id=tid,
                payload={
                    "message": "Turn interrupted because its backend runtime was no longer available."
                },
            )
        )
        seq += 1
    await _append(store, events)

    report = analyze_forensic_insights_sync(
        time_range="all", start_date="2026-12-10", end_date="2026-12-10", tz="UTC"
    )
    assert report.kpis.interrupted_turn_count == 3
    assert report.kpis.interrupted_turn_sunk_ms >= 3 * 700000
    assert report.kpis.noncompleted_turn_sunk_ms >= 3 * 700000
    assert report.kpis.provider_retry_stall_ms >= 3 * 330000
    assert report.interrupted_turns and report.interrupted_turns[0].system_caused is True
    assert report.turn_retry_stalls and report.turn_retry_stalls[0].retries == 5
    # A restart victim must be traceable to its clock window, not just to a duration: without
    # start/end a reader cannot tell which restart dropped the turn.
    victim = report.interrupted_turns[0]
    assert victim.started_at and victim.last_at, "interrupted turns must carry their window"
    assert victim.started_at < victim.last_at
    stall = report.turn_retry_stalls[0]
    assert stall.started_at and stall.last_at, "retry stalls must carry their window"

    ids = {p.id for p in report.playbooks}
    assert "recover-interrupted-turns" in ids
    assert "surface-provider-retry-stalls" in ids
    # Active-first ranking: still-firing patterns come before large stale ones.
    assert report.playbooks[0].active_24h_occurrences > 0


async def test_maso_stream_disconnect_is_a_system_interruption(hub_home: Path) -> None:
    """A provider restart drops the event stream mid-turn; that orphaned turn is system-caused.

    Live specimen (2026-12-11 15:51): the MASO runtime restarted and three interactive turns ended
    with `MASO event stream disconnected; remote execution was not stopped`, all at the restart
    second. Before this, only Hub-runtime wording matched, so provider restarts looked like human
    cancellations and their sunk time never reached the interrupted KPI.
    """
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 11, 7, 45, 29, tzinfo=timezone.utc)
    events: List[AgentStreamEvent] = [
        _ev(1, base, 0, AgentStreamEventType.TURN_STARTED, payload={"summary": "long refactor"}),
        _exec_start(2, base, 1000, "c1", "await tools.read_file({path: 'a'});"),
        _completed(3, base, 30000, "c1"),
        _ev(
            4,
            base,
            332550,
            AgentStreamEventType.ERROR,
            payload={
                "message": (
                    "MASO event stream disconnected; remote execution was not stopped. "
                    "Inspect the MASO session before retrying."
                )
            },
        ),
        _ev(
            5,
            base,
            332600,
            AgentStreamEventType.TURN_COMPLETED,
            payload={"status": "failed"},
        ),
    ]
    await _append(store, events)

    report = analyze_forensic_insights_sync(
        time_range="all", start_date="2026-12-11", end_date="2026-12-11", tz="UTC"
    )
    assert report.kpis.interrupted_turn_count == 1
    assert report.kpis.interrupted_turn_sunk_ms >= 330000
    # A dropped MASO stream is a lost provider runtime, so it belongs to the delivery/runtime
    # bucket instead of `other_provider_error` (which no playbook reads).
    assert report.kpis.provider_delivery_failures == 1
    runtime_cluster = next(c for c in report.provider_errors if c.sig == "runtime_dropped")
    assert runtime_cluster.count == 1
    assert runtime_cluster.providers == {"maso": 1}
    assert not [c for c in report.provider_errors if c.sig == "other_provider_error"]
    record = report.interrupted_turns[0]
    assert record.system_caused is True
    assert "event stream disconnected" in record.cause
    assert record.started_at and record.last_at
    # One 5.5-minute orphan is below the playbook threshold (3 turns / 30 minutes), but it is
    # already visible in the KPI and in the record list the panel shows.
    assert report.kpis.interrupted_turn_sunk_ms >= 330000


async def test_exec_data_key_value_shape_is_measured(hub_home: Path) -> None:
    """`data: [{key, value}]` is the shape MASO really sends; it must count and classify.

    Both shapes are live in the store (767 `{name, content}` entries, 107 `{key, value}`), and the
    provider rejects a mixed payload with `each data entry must have a non-empty string key and
    string value`, so a detector that only reads `name` under-reports entries and misfiles retries.
    """
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 11, 3, 0, 0, tzinfo=timezone.utc)
    key_value_exec = _ev(
        2,
        base,
        1000,
        AgentStreamEventType.TOOL_CALL_STARTED,
        call_id="kv1",
        payload={
            "tool_call_id": "kv1",
            "name": "exec",
            "args": {
                "code": "const r = await tools.run_command({command: 'python ' + DATA['py_script']});",
                "data": [{"key": "py_script", "value": "print(1)"}],
            },
        },
    )
    events: List[AgentStreamEvent] = [
        _ev(1, base, 0, AgentStreamEventType.TURN_STARTED, payload={"summary": "data shape"}),
        key_value_exec,
        _completed(
            3,
            base,
            40000,
            "kv1",
            status="failed",
            result="JavaScript error: each data entry must have a non-empty string key and string value",
        ),
        _ev(4, base, 41000, AgentStreamEventType.TURN_COMPLETED, payload={"status": "failed"}),
    ]
    await _append(store, events)

    report = analyze_forensic_insights_sync(
        time_range="all", start_date="2026-12-11", end_date="2026-12-11", tz="UTC"
    )
    assert report.kpis.maso_exec_calls == 1
    assert report.kpis.maso_exec_payload_errors == 1
    clusters = {c.cluster_id for c in report.failure_clusters}
    assert "maso_exec_data_schema" in clusters


async def test_retry_stall_counts_only_contiguous_silence(hub_home: Path) -> None:
    """A retry stall is the silent span, not the whole turn between two sporadic retries."""
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 10, 6, 0, 0, tzinfo=timezone.utc)
    retry = {"provider_status": "retrying", "text": "rate limited, retrying", "retry_count": 2}
    events: List[AgentStreamEvent] = [
        _ev(1, base, 0, AgentStreamEventType.TURN_STARTED, payload={"summary": "long run"}),
        _ev(2, base, 5000, AgentStreamEventType.STATUS, payload=retry),
        # Progress at 65s closes the first 60s of silence.
        _exec_start(3, base, 65000, "c1", "await tools.read_file({path: 'a'});"),
        _completed(4, base, 70000, "c1"),
        _ev(5, base, 300000, AgentStreamEventType.STATUS, payload=retry),
        _ev(6, base, 360000, AgentStreamEventType.TURN_COMPLETED, payload={"status": "completed"}),
    ]
    await _append(store, events)

    report = analyze_forensic_insights_sync(
        time_range="all", start_date="2026-12-10", end_date="2026-12-10", tz="UTC"
    )
    # Two 60s silent spans, not the 355s between the first retry and the turn end.
    assert 110000 <= report.kpis.provider_retry_stall_ms <= 130000


async def test_wait_cell_is_polling_not_an_exec_round_trip(hub_home: Path) -> None:
    """`wait(cell_id=...)` polls a running cell; it is not a single-call `exec` round-trip."""
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 10, 5, 0, 0, tzinfo=timezone.utc)
    events: List[AgentStreamEvent] = [
        _ev(1, base, 0, AgentStreamEventType.TURN_STARTED, payload={"summary": "poll a cell"}),
        _ev(
            2,
            base,
            1000,
            AgentStreamEventType.TOOL_CALL_STARTED,
            call_id="w1",
            payload={
                "tool_call_id": "w1",
                "name": "wait",
                "args": {"cell_id": "cell-1", "yield_time_ms": 30000},
            },
        ),
        _completed(3, base, 32000, "w1", name="wait", result="still running"),
        _ev(4, base, 33000, AgentStreamEventType.TURN_COMPLETED, payload={"status": "completed"}),
    ]
    await _append(store, events)

    report = analyze_forensic_insights_sync(
        time_range="all", start_date="2026-12-10", end_date="2026-12-10", tz="UTC"
    )
    assert report.kpis.maso_exec_calls == 0
    assert report.kpis.maso_exec_single_call_steps == 0
    assert report.kpis.maso_exec_polling_calls == 1


async def test_inbox_queue_fence_uses_host_clock_and_blocks_queue(hub_home: Path) -> None:
    """A fence is timed on the host clock, to the window end, and only if it blocks the queue.

    Three live-reproduction bugs are pinned here: reading naive host-local ``created_at`` with the
    caller's display timezone (``--tz UTC`` inflated a 5-minute stall to 226 days), closing a
    still-stuck fence at ``updated_at`` instead of the window end, and counting a scheduled run
    that ended ``uncertain`` as head-of-line even though ``ChatMessageEnvelope.blocks_queue`` says
    it does not own the tab FIFO.
    """
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 10, 8, 0, 0, tzinfo=timezone.utc)
    await _append(
        store,
        [_ev(1, base, 0, AgentStreamEventType.TURN_STARTED, payload={"summary": "queue"})],
    )

    # A naive host-local `created_at` is what the live document really holds (6190 rows), next to
    # offset-aware values for newer rows.
    blocking_created = datetime(2026, 12, 10, 9, 0, 0)  # host-local wall clock
    write_document(
        hub_home / "chat_messages.json",
        {
            "messages": [
                {
                    "message_id": "m1",
                    "tab_id": "tab-a",
                    "state": "uncertain",
                    "error": "Submission may have reached provider; no automatic replay",
                    "created_at": blocking_created.isoformat(),
                    "updated_at": "2026-12-10T01:05:00Z",
                    "principal": "human",
                },
                {
                    "message_id": "m2",
                    "tab_id": "tab-b",
                    "state": "uncertain",
                    # A scheduled run never owns the tab FIFO: parked, not blocking.
                    "scheduled_run_id": "srun-1",
                    "created_at": "2026-12-10T02:00:00+00:00",
                    "updated_at": "2026-12-10T02:05:00Z",
                },
                {
                    "message_id": "m3",
                    "tab_id": "tab-c",
                    "state": "uncertain",
                    # Already proven not to own the FIFO: must be skipped entirely.
                    "queue_released": True,
                    "created_at": "2026-12-01T02:00:00+00:00",
                },
            ]
        },
    )

    state_db = hub_home / "storage.sqlite3"
    con = sqlite3.connect(str(state_db))
    with con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS hub_events ("
            "seq INTEGER PRIMARY KEY, kind TEXT, created_at REAL, task_id TEXT)"
        )
        con.execute(
            "INSERT INTO hub_events (kind, created_at, task_id) VALUES (?, ?, ?)",
            ("task_stalled", base.timestamp(), "task-1"),
        )
    con.close()

    report = analyze_forensic_insights_sync(
        time_range="all", start_date="2026-12-10", end_date="2026-12-10", tz="UTC"
    )
    assert report.kpis.queue_stall_count == 1
    assert report.kpis.queue_waiting_count == 1
    assert report.kpis.liveness_attention_events == 1
    assert any(p.id == "unblock-inbox-head-of-line" for p in report.playbooks)

    blocking = next(r for r in report.queue_stalls if r.blocks_queue)
    parked = next(r for r in report.queue_stalls if not r.blocks_queue)
    assert blocking.state == "uncertain" and blocking.ongoing is True
    assert parked.state == "uncertain"
    # The fence runs from its creation to the end of the analysed day, not to `updated_at`
    # (which is a state-touch clock five minutes later).
    window_end = datetime(2026, 12, 10, 23, 59, 59, tzinfo=timezone.utc)
    expected_ms = int(
        (window_end - blocking_created.replace(tzinfo=_host_local_tz())).total_seconds() * 1000
    )
    assert abs(blocking.stall_ms - expected_ms) <= 2000
    assert blocking.stall_ms > 3600000, "a still-stuck fence cannot collapse to a few minutes"
    assert report.kpis.queue_stall_ms == blocking.stall_ms

    # The count alone is not actionable: the alert has to be attributable to a task and a clock.
    assert report.liveness_attention, "liveness attention must record the event, not only count it"
    alert = report.liveness_attention[0]
    assert alert.kind == "task_stalled"
    assert alert.task_id == "task-1"
    assert alert.at.startswith("2026-12-10T")


async def test_serial_playbook_prices_only_non_code_mode_steps(hub_home: Path) -> None:
    """Code Mode single-call `exec` steps must not be booked twice, or 24h can exceed 7d."""
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 10, 4, 0, 0, tzinfo=timezone.utc)
    events: List[AgentStreamEvent] = [
        _ev(1, base, 0, AgentStreamEventType.TURN_STARTED, payload={"summary": "mixed chain"})
    ]
    seq = 2
    off = 1000
    # 4 one-call execs interleaved with 4 reads: 8 atomic steps, of which 4 are Code Mode.
    for i in range(4):
        cid = f"x{i}"
        events.append(_exec_start(seq, base, off, cid, f"await tools.read_file({{path: 'f{i}'}});"))
        seq += 1
        events.append(_completed(seq, base, off + 20000, cid))
        seq += 1
        off += 110000
        rid = f"r{i}"
        events.append(
            _ev(
                seq,
                base,
                off,
                AgentStreamEventType.TOOL_CALL_STARTED,
                call_id=rid,
                payload={"tool_call_id": rid, "name": "read_file", "args": {"path": f"g{i}"}},
            )
        )
        seq += 1
        events.append(_completed(seq, base, off + 20000, rid, name="read_file"))
        seq += 1
        off += 110000
    events.append(
        _ev(
            seq,
            base,
            off + 5000,
            AgentStreamEventType.TURN_COMPLETED,
            payload={"status": "completed"},
        )
    )
    await _append(store, events)

    report = analyze_forensic_insights_sync(
        time_range="all", start_date="2026-12-10", end_date="2026-12-10", tz="UTC"
    )
    k = report.kpis
    assert k.serial_single_steps == 8
    assert k.serial_code_mode_steps == 4
    assert k.serial_residual_steps == 4
    assert 0 < k.serial_residual_inter_step_wait_ms < k.serial_inter_step_wait_ms
    playbook = next(p for p in report.playbooks if p.id == "batch-serial-tool-steps")
    # The residual share is what the entry owns; the Code Mode share belongs to the other entry.
    assert playbook.occurrence_count == 4
    assert playbook.impact_ms == k.serial_residual_inter_step_wait_ms
    assert playbook.provider_occurrences.get("maso", 0) == 4
    assert playbook.active_24h_occurrences <= playbook.occurrence_count
    # The Code Mode share is still measured (it is priced by the other entry at its own threshold).
    assert k.maso_exec_single_call_steps == 4


async def test_maso_payload_playbook_prescribes_key_value_and_stays_maso_only(
    hub_home: Path,
) -> None:
    """The prescription must be the working `{key, value}` schema and MASO `exec` only."""
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 10, 5, 0, 0, tzinfo=timezone.utc)
    events: List[AgentStreamEvent] = [
        _ev(1, base, 0, AgentStreamEventType.TURN_STARTED, payload={"summary": "payloads"})
    ]
    seq = 2
    off = 1000
    for i in range(6):
        cid = f"p{i}"
        events.append(
            _exec_start(seq, base, off, cid, "await tools.run_command({command: `echo hi`});")
        )
        seq += 1
        events.append(
            _completed(
                seq,
                base,
                off + 8000,
                cid,
                status="failed",
                result="JavaScript error: SyntaxError: Unexpected token '`'",
            )
        )
        seq += 1
        off += 9000
    # A non-MASO shell typo on another provider: a CLI-flag error, not a MASO exec payload.
    events.append(
        _ev(
            seq,
            base,
            off,
            AgentStreamEventType.TOOL_CALL_STARTED,
            call_id="cli1",
            agent_type=AgentType.CLAUDE,
            payload={"tool_call_id": "cli1", "name": "shell", "args": {"cmd": "hub task --wat"}},
        )
    )
    seq += 1
    events.append(
        _completed(
            seq,
            base,
            off + 3000,
            "cli1",
            name="shell",
            status="failed",
            result="error: unexpected argument '--wat' found",
        )
    )
    events.append(
        _ev(
            seq + 1,
            base,
            off + 4000,
            AgentStreamEventType.TURN_COMPLETED,
            payload={"status": "completed"},
        )
    )
    await _append(store, events)

    report = analyze_forensic_insights_sync(
        time_range="all", start_date="2026-12-10", end_date="2026-12-10", tz="UTC"
    )
    assert report.kpis.maso_exec_payload_errors == 6
    playbook = next(p for p in report.playbooks if p.id == "fix-maso-exec-data-payloads")
    assert "{key, value}" in playbook.concrete_fix
    assert "DATA[key]" in playbook.concrete_fix
    # The broken shape may only be named as the failure mode, never prescribed.
    assert "data: [{name, content}]" not in playbook.concrete_fix
    assert "DATA[name]" not in playbook.concrete_fix
    # The non-MASO CLI typo stays a CLI typo: it must not be attributed to the MASO playbook.
    assert playbook.provider_occurrences.get("claude", 0) == 0


async def test_bare_interrupted_and_unclosed_turns_are_system_caused(hub_home: Path) -> None:
    """Antigravity's bare `interrupted` and a turn with no terminal event are both losses.

    The live store shows 8 Antigravity failures whose message is exactly `interrupted`, plus turns
    that end without `turn_completed` or an error at all (Hub/provider restart). Both used to be
    invisible to `interrupted_turn_count`.
    """
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 10, 6, 0, 0, tzinfo=timezone.utc)
    window_end = datetime(2026, 12, 10, 23, 59, 59, tzinfo=timezone.utc)
    events: List[AgentStreamEvent] = [
        # Antigravity: provider CLI killed, message is the bare word.
        _ev(
            1,
            base,
            0,
            AgentStreamEventType.TURN_STARTED,
            turn_id="ag-1",
            payload={"summary": "ag"},
        ),
        _ev(
            2,
            base,
            600000,
            AgentStreamEventType.ERROR,
            turn_id="ag-1",
            agent_type=AgentType.ANTIGRAVITY,
            payload={"message": "interrupted"},
        ),
        # MASO: the stream simply stops two hours before the window end (no completion, no error).
        _ev(
            3,
            base,
            0,
            AgentStreamEventType.TURN_STARTED,
            turn_id="orphan-1",
            payload={"summary": "orphan"},
        ),
        _exec_start(4, base, 1000, "c1", "await tools.read_file({path: 'a'});"),
        _completed(5, base, 5000, "c1"),
        # A turn still in flight at the window end must NOT be booked as sunk.
        _ev(
            6,
            window_end - timedelta(minutes=5),
            0,
            AgentStreamEventType.TURN_STARTED,
            turn_id="live-1",
            payload={"summary": "still running"},
        ),
    ]
    await _append(store, events)

    report = analyze_forensic_insights_sync(
        time_range="all", start_date="2026-12-10", end_date="2026-12-10", tz="UTC"
    )
    causes = {r.turn_id: r.cause for r in report.interrupted_turns}
    assert "ag-1" in causes and "interrupted" in causes["ag-1"].lower()
    assert "stream ended without turn_completed" in causes.get("orphan-1", "")
    assert "live-1" not in causes
    assert report.kpis.interrupted_turn_count == 2


async def test_first_turn_injection_is_priced_once_per_session_and_reads_usage(
    hub_home: Path,
) -> None:
    """One hit per session, full prompt impact, and a Turn-1 token footprint for human Chats."""
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)
    events: List[AgentStreamEvent] = []
    seq = 1
    # Same session, three turns whose prompt keeps growing past the 20k-char threshold.
    for i, chars in enumerate((25000, 30000, 40000)):
        tid = f"grow-{i}"
        events.append(
            _ev(
                seq,
                base,
                i * 60000,
                AgentStreamEventType.TURN_STARTED,
                turn_id=tid,
                payload={"summary": "x" * chars},
            )
        )
        seq += 1
        events.append(
            _ev(
                seq,
                base,
                i * 60000 + 1000,
                AgentStreamEventType.TURN_COMPLETED,
                turn_id=tid,
                payload={"status": "completed"},
            )
        )
        seq += 1
    # A human Chat: the summary is just the user's own message, but Turn 1 already prefills a
    # large fixed preamble (240k input, none cached, over two LLM steps). It is a different
    # provider so it is a different session key on the same tab.
    human_events = [
        _ev(
            seq,
            base,
            300000,
            AgentStreamEventType.TURN_STARTED,
            turn_id="human-1",
            agent_type=AgentType.ANTIGRAVITY,
            payload={"summary": "hi"},
        ),
        _ev(
            seq + 1,
            base,
            301000,
            AgentStreamEventType.TOOL_CALL_STARTED,
            turn_id="human-1",
            agent_type=AgentType.ANTIGRAVITY,
            call_id="h1",
            payload={"tool_call_id": "h1", "name": "read_file", "args": {"path": "a"}},
        ),
        _completed(
            seq + 2,
            base,
            302000,
            "h1",
            name="read_file",
            agent_type=AgentType.ANTIGRAVITY,
            turn_id="human-1",
        ),
        _ev(
            seq + 3,
            base,
            303000,
            AgentStreamEventType.TURN_COMPLETED,
            turn_id="human-1",
            agent_type=AgentType.ANTIGRAVITY,
            # The provider reports usage as a nested object; the distiller reads `usage.input`.
            payload={"status": "completed", "usage": {"input": 240000, "cached": 0}},
        ),
    ]
    await _append(store, events)
    # A second stream is a second session (the session key is tab:provider).
    human_store = AgentStreamStore("terminal-tabs", STREAM + "-human")
    await _append(
        human_store,
        [
            ev.model_copy(update={"session_id": STREAM + "-human", "tab_id": "tab-human"})
            for ev in human_events
        ],
    )

    report = analyze_forensic_insights_sync(
        time_range="all", start_date="2026-12-10", end_date="2026-12-10", tz="UTC"
    )
    assert report.kpis.first_turn_sessions == 2
    assert report.kpis.first_turn_prompt_chars_max == 40000
    assert report.kpis.first_turn_token_sessions == 1
    assert report.kpis.first_turn_uncached_per_step_max == 120000
    playbook = next(p for p in report.playbooks if p.id == "trim-first-turn-injection")
    # Growing prompts inside one session are one injected payload, priced once at its full size.
    assert playbook.provider_occurrences == {"maso": 1, "antigravity": 1}
    assert playbook.active_24h_occurrences <= playbook.occurrence_count


async def test_first_turn_injection_tracks_largest_injected_prompt(hub_home: Path) -> None:
    """The fixed part of a session's injection is the largest prompt it repeats."""
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 10, 9, 0, 0, tzinfo=timezone.utc)
    big = "x" * 30000
    events: List[AgentStreamEvent] = [
        _ev(1, base, 0, AgentStreamEventType.TURN_STARTED, turn_id="t1", payload={"summary": "hi"}),
        _ev(
            2,
            base,
            1000,
            AgentStreamEventType.TURN_COMPLETED,
            turn_id="t1",
            payload={"status": "completed"},
        ),
        _ev(
            3,
            base,
            2000,
            AgentStreamEventType.TURN_STARTED,
            turn_id="t2",
            payload={"summary": big, "metadata": {"origin": "scheduled_task"}},
        ),
        _ev(
            4,
            base,
            3000,
            AgentStreamEventType.TURN_COMPLETED,
            turn_id="t2",
            payload={"status": "completed"},
        ),
    ]
    await _append(store, events)

    # A scheduled turn is non-human, so the scheduled prompt is only visible with automated turns
    # included - the same switch the CLI exposes for maintenance windows.
    report = analyze_forensic_insights_sync(
        time_range="all",
        start_date="2026-12-10",
        end_date="2026-12-10",
        tz="UTC",
        include_automated=True,
    )
    assert report.kpis.first_turn_sessions >= 1
    assert report.kpis.first_turn_prompt_chars_max == 30000
    assert report.first_turn_injection and report.first_turn_injection[0].origin == "scheduled_task"
    assert any(p.id == "trim-first-turn-injection" for p in report.playbooks)


def test_forensic_cache_key_carries_distill_version() -> None:
    """A blob distilled by an older payload shape must not be served, and a fresh run must hit."""
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE stream_events ("
        "name TEXT, sequence INTEGER, turn_id TEXT, kind TEXT, body BLOB)"
    )
    db.execute(
        "INSERT INTO stream_events (name, sequence, turn_id, kind, body) VALUES (?, ?, ?, ?, ?)",
        (
            1,
            1,
            "t1",
            "turn_started",
            pack(
                {
                    "created_at": "2026-12-10T00:00:00Z",
                    "agent_type": "maso",
                    "payload": {"summary": "first", "metadata": {"origin": "web"}},
                }
            ),
        ),
    )
    rollup = sqlite3.connect(":memory:")
    rollup.execute(
        "CREATE TABLE stream_forensic_cache ("
        "stream_id INTEGER PRIMARY KEY, fingerprint TEXT, forensic_zblob BLOB)"
    )
    # Shape produced before `summary_chars`/exec scans existed, stored under an old version.
    old_shape = {"t1": [[1, "turn_started", "2026-12-10T00:00:00Z", {"agent_type": "maso"}]]}
    rollup.execute(
        "INSERT INTO stream_forensic_cache VALUES (?, ?, ?)",
        (1, "0:fp-1", pack(old_shape)),
    )
    rollup.commit()

    def cached_fps() -> Dict[int, str]:
        """Read the cache key the way the analyzer does, so the write path is covered too."""
        return {
            int(sid): str(fp)
            for sid, fp in rollup.execute(
                "SELECT stream_id, fingerprint FROM stream_forensic_cache"
            ).fetchall()
        }

    def load(writes: List[Any]) -> Dict[str, List[Tuple[int, str, str, Dict[str, Any]]]]:
        return load_forensic_turns_cached(
            db,
            rollup,
            stream_id=1,
            zbytes=b"",
            fingerprint="fp-1",
            extract_cmd_fn=lambda name, args: "",
            extract_err_tail_fn=lambda value: "",
            pending_writes=writes,
            cached_forensic_fps=cached_fps(),
        )

    writes: List[Any] = []
    recomputed = load(writes)
    assert recomputed["t1"][0][3].get("summary_chars") == 5, "a stale version must recompute"
    assert writes, "a version mismatch must re-cache the recomputed payload"
    assert (
        writes[0][1] == f"{FORENSIC_DISTILL_VERSION}:fp-1"
    ), "the stored key must carry the distill version, otherwise the next run misses forever"

    rollup.executemany(
        "INSERT OR REPLACE INTO stream_forensic_cache (stream_id, fingerprint, forensic_zblob)"
        " VALUES (?, ?, ?)",
        writes,
    )
    rollup.commit()

    writes.clear()
    assert load(writes) == recomputed, "the second run at the current version is a cache hit"
    assert not writes, "a cache hit must not rewrite the row"


async def test_ongoing_queue_fence_prices_at_most_one_hour(hub_home: Path) -> None:
    """A week-old parked envelope is a record to release, not a week of recoverable latency.

    Exposure (`queue_stall_ms`) stays truthful, but the playbook may only claim one hour per
    envelope; otherwise a single abandoned message becomes the largest "saveable" item on the
    panel and hides the bottlenecks that are actually costing time today.
    """
    store = AgentStreamStore("terminal-tabs", STREAM)
    base = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    await _append(
        store,
        [_ev(1, base, 0, AgentStreamEventType.TURN_STARTED, payload={"summary": "queue"})],
    )
    write_document(
        hub_home / "chat_messages.json",
        {
            "messages": [
                {
                    "message_id": "stale",
                    "tab_id": "tab-stale",
                    "state": "uncertain",
                    "created_at": "2026-12-01T08:00:00+00:00",
                    "principal": "human",
                },
                {
                    "message_id": "fresh",
                    "tab_id": "tab-fresh",
                    "state": "uncertain",
                    "created_at": "2026-12-10T20:00:00+00:00",
                    "principal": "human",
                },
            ]
        },
    )

    report = analyze_forensic_insights_sync(
        time_range="all", start_date="2026-12-01", end_date="2026-12-10", tz="UTC"
    )
    assert report.kpis.queue_stall_count == 2
    # Nine days of exposure for the stale fence, plus four hours for the fresh one.
    assert report.kpis.queue_stall_ms > 8 * 86400000
    playbook = next(p for p in report.playbooks if p.id == "unblock-inbox-head-of-line")
    window_end = datetime(2026, 12, 10, 23, 59, 59, tzinfo=timezone.utc)
    fresh_ms = int(
        (window_end - datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc)).total_seconds() * 1000
    )
    capped = 3600000 + min(fresh_ms, 3600000)
    assert abs(playbook.impact_ms - capped) <= 2000
    assert playbook.estimated_save_ms == int(playbook.impact_ms * 0.80)
    assert playbook.impact_ms < report.kpis.queue_stall_ms
    assert "1h" in playbook.why


def test_exec_data_schema_requires_payload_context() -> None:
    """A bare `string value` in an embedded script is not payload-schema drift.

    The widest clause used to be `"string value" in error`, so an ordinary Python `TypeError`
    raised inside `exec` was filed under `maso_exec_data_schema` and inflated the payload
    playbook. Only the `data` entry contract itself may match now.
    """
    from claude_hub.services.session_timing_detectors import _classify_failure

    contract_msg = (
        "Error: each data entry must have a non-empty string key and string value, "
        "received keys: name, content"
    )
    assert _classify_failure("maso", "exec", "await tools.x()", contract_msg)[0] == (
        "maso_exec_data_schema"
    )
    unrelated = "TypeError: expected string value for argument 'label'"
    assert _classify_failure("maso", "exec", "python -c 'print(1)'", unrelated)[0] != (
        "maso_exec_data_schema"
    )
    # Key/value wording alone still identifies the drift.
    assert (
        _classify_failure("maso", "exec", "await tools.x()", "data: {name, content}")[0]
        != "maso_exec_data_schema"
    )
    assert _classify_failure("codex", "exec", "await tools.x()", contract_msg)[0] != (
        "maso_exec_data_schema"
    )


def test_markdown_renders_fixed_offset_timezone_labels() -> None:
    """`--tz UTC+08:00` must render +08:00, not silently fall back to UTC.

    `_stamp_cell`/`_window_cell` used `ZoneInfo(tz_name)` directly; a fixed-offset label raised
    ZoneInfoNotFoundError and every timestamp printed eight hours off for a UTC+08:00 client.
    """
    from claude_hub.services.session_timing_markdown import _stamp_cell, _window_cell
    from claude_hub.services.token_usage_helpers import resolve_usage_timezone

    # Reachability: a browser client sends only `utc_offset_minutes`, and the report therefore
    # carries the fixed-offset label `UTC+08:00` rather than an IANA name.
    assert resolve_usage_timezone(None, 480)[1] == "UTC+08:00"
    assert _stamp_cell("2026-12-11T07:45:29Z", "UTC+08:00") == "12-11 15:45:29"
    assert _stamp_cell("2026-12-11T07:45:29Z", "UTC+08:00") == _stamp_cell(
        "2026-12-11T07:45:29Z", "Asia/Shanghai"
    )
    assert _stamp_cell("2026-12-11T07:45:29Z", "+0530") == "12-11 13:15:29"
    assert _stamp_cell("2026-12-11T07:45:29Z", "UTC-05:00") == "12-11 02:45:29"
    assert (
        _window_cell("2026-12-11T07:45:29Z", "2026-12-11T09:05:29Z", "UTC+08:00")
        == "12-11 15:45 -> 17:05"
    )
    # An unknown label still degrades to UTC rather than raising.
    assert _stamp_cell("2026-12-11T07:45:29Z", "Not/AZone") == "12-11 07:45:29"
