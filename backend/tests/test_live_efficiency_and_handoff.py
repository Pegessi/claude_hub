"""Comprehensive tests for LiveEfficiencyTracker, main-chat handoff, and subagent escalation."""

from __future__ import annotations

import asyncio
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient

from claude_hub.api.routes.agent_stream import messages as chat_messages
from claude_hub.api.subagents import router as subagents_router
from claude_hub.api.tabs import router as tabs_router
from claude_hub.auth.dependencies import get_current_user
from claude_hub.cli.commands.rest import tab as tab_cli
from claude_hub.cli.commands.subagents import agent as agent_cli
from claude_hub.models import (
    AgentStreamEvent,
    AgentStreamEventType,
    AgentType,
    ChatMode,
    ExecutionTarget,
    SessionKind,
    TerminalTab,
    User,
)
from claude_hub.models.chat_message import ChatMessageEnvelope
from claude_hub.models.subagent import (
    SubagentCreate,
    SubagentSalvageDigest,
    SubagentTurnStatus,
)
from claude_hub.services.chat_message_inbox import ChatMessageInbox, InboxEvidence, InboxTarget
from claude_hub.services.context_handoff import (
    DIGEST_MAX_BYTES,
    HANDOFF_MAX_BYTES,
    ActiveSubagentBrief,
    build_handoff_package,
    build_tab_history_digest,
    build_tab_share_text,
    get_handoff_links,
    handoff_closing_instruction,
    handoff_tab_name,
    record_handoff_link,
)
from claude_hub.services.efficiency_tracker import (
    EfficiencySnapshot,
    LiveEfficiencyTracker,
    canonical_args_sha256,
    evaluate_main_chat_banner,
    hydrate_snapshot_from_events,
)
from claude_hub.services.subagent_timeout import (
    TurnDeadlineController,
    TurnProgressSnapshot,
)
from claude_hub.services.subagents import SubagentRuntime, SubagentService, set_subagent_service


def _ev(
    etype: AgentStreamEventType,
    payload: Dict[str, Any],
    *,
    turn_id: str = "t1",
    call_id: Optional[str] = None,
    created_at: Optional[datetime] = None,
    seq: int = 1,
) -> AgentStreamEvent:
    return AgentStreamEvent(
        session_id="terminal-tab-tab1",
        tab_id="tab1",
        agent_type=AgentType.MASO,
        type=etype,
        turn_id=turn_id,
        call_id=call_id,
        payload=payload,
        stream_sequence=seq,
        created_at=created_at or datetime.now(timezone.utc),
    )


# ── 1. LiveEfficiencyTracker: SHA-256 full-arg dedupe & 24M heavy task immunity ──


def test_canonical_sha256_distinguishes_long_shared_shell_prefix() -> None:
    shared_prefix = "export R=/home/tiger/very/long/path/prefix/" + ("x" * 350) + "; "
    h1 = canonical_args_sha256("bash", {"command": shared_prefix + "pytest tests/test_a.py"})
    h2 = canonical_args_sha256("bash", {"command": shared_prefix + "pytest tests/test_b.py"})
    h3 = canonical_args_sha256("bash", {"command": shared_prefix + "pytest tests/test_a.py"})
    assert h1 != h2
    assert h1 == h3

    tracker = LiveEfficiencyTracker(session_id="s1", agent_type="codex")
    tracker.on_turn_started(now_mono=10.0, now_wall=1000.0)
    for i in range(6):
        cmd = shared_prefix + f"pytest tests/test_{i}.py"
        tracker.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_STARTED,
                {"name": "bash", "args": {"command": cmd}},
                call_id=f"c{i}",
            ),
            now_mono=11.0 + i * 2,
            now_wall=1001.0 + i * 2,
        )
        tracker.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_COMPLETED,
                {"name": "bash", "status": "completed", "result": "ok"},
                call_id=f"c{i}",
            ),
            now_mono=12.0 + i * 2,
            now_wall=1002.0 + i * 2,
        )
    snap = tracker.snapshot(now_mono=25.0, now_wall=1015.0)
    assert snap.efficiency_state == "healthy"
    assert snap.unique_call_ratio == 1.0


def test_exact_repeat_triggers_at_three_identical_calls() -> None:
    tracker = LiveEfficiencyTracker(session_id="s-rep", agent_type="maso")
    tracker.on_turn_started(now_mono=0.0, now_wall=1000.0)
    for i in range(3):
        tracker.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_STARTED,
                {
                    "name": "read_file",
                    "args": {"path": "/repo/app.py", "start_line": 1, "end_line": 50},
                },
                call_id=f"r{i}",
            ),
            now_mono=1.0 + i,
            now_wall=1001.0 + i,
        )
        tracker.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_COMPLETED,
                {"name": "read_file", "status": "completed", "result": "code"},
                call_id=f"r{i}",
            ),
            now_mono=1.5 + i,
            now_wall=1001.5 + i,
        )
    snap = tracker.snapshot(now_mono=5.0, now_wall=1005.0)
    assert snap.efficiency_state == "exact_repeat"
    assert snap.advisory_reason and "3x" in snap.advisory_reason


def test_high_output_24m_heavy_task_has_zero_false_positives() -> None:
    """Simulates a 24M cumulative input token engineering task across 90 files & 16 edits."""
    tracker = LiveEfficiencyTracker(session_id="s-heavy", agent_type="maso")
    tracker.on_turn_started(now_mono=0.0, now_wall=1000.0)
    t = 1.0
    cumulative_input = 0
    for step in range(200):
        # Single-call prompt stays bounded (100K..150K) while cumulative sum exceeds 24M.
        single_call_tokens = 100_000 + (step % 50) * 1_000
        cumulative_input += single_call_tokens
        tracker.observe_raw_record(
            {
                "type": "post_llm_response",
                "root_agent_id": "root",
                "data": {
                    "agent_id": "root",
                    "usage": {
                        "input_tokens": single_call_tokens,
                        "cached_tokens": int(single_call_tokens * 0.92),
                    },
                },
            },
            now_mono=t,
            now_wall=1000.0 + t,
        )
        args: Dict[str, Any]
        if step % 12 == 11:
            tool_name = "edit_file"
            args = {"path": f"/repo/src/mod_{step % 16}.py", "old": f"v{step}", "new": f"v{step+1}"}
        else:
            tool_name = "read_file"
            args = {"path": f"/repo/src/file_{step % 95}.py", "start_line": 1, "end_line": 120}
        cid = f"heavy-{step}"
        tracker.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_STARTED,
                {"name": tool_name, "args": args},
                call_id=cid,
            ),
            now_mono=t + 0.5,
            now_wall=1000.0 + t + 0.5,
        )
        tracker.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_COMPLETED,
                {"name": tool_name, "status": "completed", "result": "ok"},
                call_id=cid,
            ),
            now_mono=t + 1.0,
            now_wall=1000.0 + t + 1.0,
        )
        t += 5.0
        snap = tracker.snapshot(now_mono=t, now_wall=1000.0 + t)
        assert (
            snap.efficiency_state == "healthy"
        ), f"false positive at step {step}: {snap.advisory_reason}"

    assert cumulative_input >= 24_000_000
    final_snap = tracker.snapshot(now_mono=t, now_wall=1000.0 + t)
    assert final_snap.last_call_input_tokens is not None
    assert final_snap.last_call_input_tokens < 200_000  # Real single-call watermark, NOT 24M sum!
    assert final_snap.novel_progress_count >= 95

    # Healthy heavy task renews normally in TurnDeadlineController.
    ctrl = TurnDeadlineController(1200.0, started_at=0.0)
    decision = ctrl.evaluate(
        1000.0,
        TurnProgressSnapshot(
            last_activity_at=995.0,
            efficiency_state=final_snap.efficiency_state,
            novel_progress_count=final_snap.novel_progress_count,
            tool_calls_total=final_snap.tool_calls_total,
            unique_call_ratio=final_snap.unique_call_ratio,
        ),
    )
    assert decision.renewal_count == 1
    assert decision.pause_auto_renew is False


def test_pathological_states_ping_pong_error_loop_read_stall_polling_and_recovery() -> None:
    # 1. Ping-pong A -> B -> A -> B with no writes, then write recovers.
    tr = LiveEfficiencyTracker(session_id="pp", agent_type="claude")
    tr.on_turn_started(now_mono=0.0, now_wall=100.0)
    seq = [
        ("grep", {"pattern": "foo", "path": "/repo/a.py"}),
        ("read_file", {"path": "/repo/b.py", "start_line": 1, "end_line": 20}),
        ("grep", {"pattern": "foo", "path": "/repo/a.py"}),
        ("read_file", {"path": "/repo/b.py", "start_line": 1, "end_line": 20}),
    ]
    for idx, (name, args) in enumerate(seq):
        tr.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_STARTED,
                {"name": name, "args": args},
                call_id=f"p{idx}",
            ),
            now_mono=idx * 2.0 + 1,
        )
        tr.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_COMPLETED,
                {"status": "completed", "result": "x"},
                call_id=f"p{idx}",
            ),
            now_mono=idx * 2.0 + 2,
        )
    assert tr.snapshot(now_mono=10.0).efficiency_state == "ping_pong"

    # Successful write clears ping_pong immediately.
    tr.observe_event(
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "edit_file", "args": {"path": "/repo/b.py"}},
            call_id="w1",
        ),
        now_mono=11.0,
    )
    tr.observe_event(
        _ev(
            AgentStreamEventType.TOOL_CALL_COMPLETED,
            {"status": "completed", "result": "patched"},
            call_id="w1",
        ),
        now_mono=12.0,
    )
    assert tr.snapshot(now_mono=12.5).efficiency_state == "healthy"

    # 2. Error loop (3 consecutive tool failures).
    for idx in range(3):
        tr.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_STARTED,
                {"name": "bash", "args": {"command": f"pytest -k test_{idx}"}},
                call_id=f"e{idx}",
            ),
            now_mono=20.0 + idx * 2,
        )
        tr.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_COMPLETED,
                {"status": "failed", "exit_code": 1, "result": "AssertionError"},
                call_id=f"e{idx}",
            ),
            now_mono=21.0 + idx * 2,
        )
    assert tr.snapshot(now_mono=26.0).efficiency_state == "error_loop"

    # 3. Read stall (12 consecutive read-only steps with 0 new files).
    tr_read = LiveEfficiencyTracker(session_id="rs", agent_type="claude")
    tr_read.on_turn_started(now_mono=0.0, now_wall=100.0)
    # Seed 2 known files first.
    for p in ("/repo/x.py", "/repo/y.py"):
        tr_read._seen_files_session.add(p)
    for idx in range(12):
        path = "/repo/x.py" if idx % 2 == 0 else "/repo/y.py"
        tr_read.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_STARTED,
                {
                    "name": "read_file",
                    "args": {"path": path, "start_line": idx * 10 + 1, "end_line": idx * 10 + 9},
                },
                call_id=f"rs{idx}",
            ),
            now_mono=float(idx * 2 + 1),
        )
        tr_read.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_COMPLETED,
                {"status": "completed", "result": "lines"},
                call_id=f"rs{idx}",
            ),
            now_mono=float(idx * 2 + 2),
        )
    assert tr_read.snapshot(now_mono=30.0).efficiency_state == "read_stall"

    # 4. Polling blocked (wait/sleep occupying >= 45% and >= 180s with no novel progress).
    tr_poll = LiveEfficiencyTracker(session_id="poll", agent_type="maso")
    tr_poll.on_turn_started(now_mono=0.0, now_wall=100.0)
    tr_poll.observe_event(
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "wait", "args": {"cell_id": "c1"}},
            call_id="w-poll",
        ),
        now_mono=10.0,
    )
    snap_poll = tr_poll.snapshot(now_mono=220.0)
    assert snap_poll.efficiency_state == "polling_blocked"
    assert snap_poll.poll_blocked_seconds >= 200.0


def test_inflight_soft_nudges_fire_once_per_category_and_respect_edit_invalidation() -> None:
    tr = LiveEfficiencyTracker(session_id="nudge", agent_type="maso", nudge_cooldown_seconds=0.0)
    tr.on_turn_started(now_mono=0.0, now_wall=100.0)

    # 1. 8 consecutive single-tool readonly steps -> 1 serial_readonly_chain nudge only.
    serial_nudges = []
    for i in range(10):
        n1 = tr.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_STARTED,
                {
                    "name": "read_file",
                    "args": {"path": f"/repo/f{i}.py", "start_line": 1, "end_line": 20},
                },
                call_id=f"sr{i}",
            ),
            now_mono=float(i * 2 + 1),
        )
        n2 = tr.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_COMPLETED,
                {"status": "completed", "result": "ok"},
                call_id=f"sr{i}",
            ),
            now_mono=float(i * 2 + 2),
        )
        for n in (n1, n2):
            if n is not None:
                serial_nudges.append(n)
    assert [n.category for n in serial_nudges] == ["serial_readonly_chain"]

    # 2. Overlapping read of unmodified file -> redundant_file_read nudge once.
    n_dup = tr.observe_event(
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "read_file", "args": {"path": "/repo/f0.py", "start_line": 5, "end_line": 25}},
            call_id="dup1",
        ),
        now_mono=30.0,
    )
    assert n_dup is not None and n_dup.category == "redundant_file_read"
    tr.observe_event(
        _ev(
            AgentStreamEventType.TOOL_CALL_COMPLETED,
            {"status": "completed", "result": "ok"},
            call_id="dup1",
        ),
        now_mono=31.0,
    )

    # Editing a file clears its read-range cache on a fresh tracker (no false redundant_file_read).
    tr2 = LiveEfficiencyTracker(
        session_id="edit-inv", agent_type="maso", nudge_cooldown_seconds=0.0
    )
    tr2.on_turn_started(now_mono=0.0, now_wall=100.0)
    tr2.observe_event(
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "read_file", "args": {"path": "/repo/a.py", "start_line": 1, "end_line": 50}},
            call_id="r1",
        ),
        now_mono=1.0,
    )
    tr2.observe_event(
        _ev(
            AgentStreamEventType.TOOL_CALL_COMPLETED,
            {"status": "completed", "result": "ok"},
            call_id="r1",
        ),
        now_mono=2.0,
    )
    tr2.observe_event(
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "edit_file", "args": {"path": "/repo/a.py"}},
            call_id="e1",
        ),
        now_mono=3.0,
    )
    tr2.observe_event(
        _ev(
            AgentStreamEventType.TOOL_CALL_COMPLETED,
            {"status": "completed", "result": "ok"},
            call_id="e1",
        ),
        now_mono=4.0,
    )
    n_after_edit = tr2.observe_event(
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "read_file", "args": {"path": "/repo/a.py", "start_line": 1, "end_line": 50}},
            call_id="r2",
        ),
        now_mono=5.0,
    )
    assert n_after_edit is None

    # 3. 2 consecutive >12KB tool results -> large_tool_output nudge once.
    big = "A" * (13 * 1024)
    large_nudges = []
    for i in range(3):
        tr2.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_STARTED,
                {"name": "bash", "args": {"command": f"dump {i}"}},
                call_id=f"b{i}",
            ),
            now_mono=10.0 + i * 2,
        )
        n = tr2.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_COMPLETED,
                {"status": "completed", "result": big},
                call_id=f"b{i}",
            ),
            now_mono=11.0 + i * 2,
        )
        if n is not None:
            large_nudges.append(n)
    assert [n.category for n in large_nudges] == ["large_tool_output"]


def test_single_call_usage_extraction_rejects_cumulative_only_codex_and_tracks_compaction() -> None:
    tr = LiveEfficiencyTracker(session_id="usage", agent_type="codex")
    tr.on_turn_started(now_mono=0.0, now_wall=1000.0)
    # Cumulative-only Codex payload must NOT pollute last_call_input_tokens.
    tr.observe_raw_record(
        {
            "method": "thread/tokenUsage/updated",
            "params": {"tokenUsage": {"total": {"inputTokens": 999_000}}},
        },
        now_mono=1.0,
    )
    assert tr.last_call_input_tokens is None
    # Single-call `last` payload IS recorded.
    tr.observe_raw_record(
        {
            "method": "thread/tokenUsage/updated",
            "params": {
                "tokenUsage": {
                    "total": {"inputTokens": 999_000},
                    "last": {"inputTokens": 120_000, "cachedInputTokens": 90_000},
                }
            },
        },
        now_mono=2.0,
    )
    assert tr.last_call_input_tokens == 120_000
    # Sharp >= 30% & >= 25K drop counts as compaction.
    tr.observe_raw_record(
        {
            "method": "thread/tokenUsage/updated",
            "params": {
                "tokenUsage": {"last": {"inputTokens": 60_000, "cachedInputTokens": 10_000}}
            },
        },
        now_mono=30.0,
    )
    assert tr.compaction_count == 1
    # Explicit MASO context_condensed status event latches pending compaction and
    # only increments compaction_count once the next single-call drops >=15% AND >=15K.
    tr.observe_event(
        _ev(
            AgentStreamEventType.STATUS,
            {"provider_status": "context_condensed", "text": "Condensed"},
        ),
        now_mono=60.0,
    )
    assert tr.compaction_count == 1
    tr.record_single_call_usage(40_000, now_mono=70.0)
    assert tr.compaction_count == 2


# ── 2. Tier-1 120s self-rescue, Tier-2 advisory withdrawal & 5-min fallback ──


def test_tier1_120s_self_rescue_and_recovery_without_parent_alarm() -> None:
    ctrl = TurnDeadlineController(1200.0, started_at=0.0, has_parent=True)

    # First pathological poll -> Tier-1 nudge issued, auto-renewal blocked, NO parent advisory.
    d1 = ctrl.evaluate(
        1000.0,
        TurnProgressSnapshot(
            last_activity_at=995.0,
            efficiency_state="error_loop",
            advisory_reason="3 consecutive errors",
            novel_progress_count=2,
            can_steer_in_place=True,
        ),
    )
    assert d1.self_nudge_prompt is not None
    assert d1.parent_advisory_kind is None
    assert d1.renewal_count == 0  # Blind auto-renewal blocked!

    # Within 120s observation window, subagent makes novel progress -> silent recovery.
    d2 = ctrl.evaluate(
        1060.0,
        TurnProgressSnapshot(
            last_activity_at=1058.0,
            efficiency_state="healthy",
            novel_progress_count=3,
        ),
    )
    assert d2.parent_advisory_kind is None
    assert d2.withdraw_advisory is False
    assert d2.renewal_count == 1  # Healthy progress resumes renewal!


def test_tier2_advisory_escalation_recovery_withdrawal_and_5min_unresponsive_fallback() -> None:
    # Scenario A: Tier 1 fails -> Tier 2 advisory -> subagent later self-recovers -> withdraw_advisory=True.
    ctrl = TurnDeadlineController(1800.0, started_at=0.0, has_parent=True)
    d1 = ctrl.evaluate(
        100.0,
        TurnProgressSnapshot(
            last_activity_at=99.0,
            efficiency_state="exact_repeat",
            advisory_reason="repeated 3x",
            novel_progress_count=1,
        ),
    )
    assert d1.self_nudge_prompt is not None

    # After 120s still stuck -> Tier 2 parent advisory emitted.
    d2 = ctrl.evaluate(
        225.0,
        TurnProgressSnapshot(
            last_activity_at=224.0,
            efficiency_state="exact_repeat",
            advisory_reason="repeated 5x",
            novel_progress_count=1,
        ),
    )
    assert d2.parent_advisory_kind == "inefficiency_alert"
    assert ctrl.parent_advisory_pending is True

    # Before parent consumes it, subagent recovers -> signals withdraw_advisory!
    d3 = ctrl.evaluate(
        260.0,
        TurnProgressSnapshot(
            last_activity_at=259.0,
            efficiency_state="healthy",
            novel_progress_count=2,
        ),
    )
    assert d3.withdraw_advisory is True
    assert ctrl.parent_advisory_pending is False

    # Scenario B: Parent never responds within 5 minutes -> pause_auto_renew locked,
    # NO forced kill, remaining budget naturally enters wind_down -> expires cleanly.
    ctrl_unresp = TurnDeadlineController(1800.0, started_at=0.0, has_parent=True)
    ctrl_unresp.evaluate(
        100.0,
        TurnProgressSnapshot(
            last_activity_at=99.0, efficiency_state="polling_blocked", novel_progress_count=0
        ),
    )
    d_esc = ctrl_unresp.evaluate(
        225.0,
        TurnProgressSnapshot(
            last_activity_at=224.0, efficiency_state="polling_blocked", novel_progress_count=0
        ),
    )
    assert d_esc.parent_advisory_kind == "inefficiency_alert"
    assert ctrl_unresp.pause_auto_renew is False

    # 305s after escalation -> 5-min fallback locks pause_auto_renew=True without killing!
    d_5m = ctrl_unresp.evaluate(
        530.0,
        TurnProgressSnapshot(
            last_activity_at=529.0, efficiency_state="polling_blocked", novel_progress_count=0
        ),
    )
    assert d_5m.expired is False
    assert d_5m.pause_auto_renew is True
    assert ctrl_unresp.pause_auto_renew is True

    # Even if close to deadline with fresh activity, auto-renewal stays locked and wind_down fires.
    d_wd = ctrl_unresp.evaluate(
        1700.0,
        TurnProgressSnapshot(
            last_activity_at=1699.0, efficiency_state="healthy", novel_progress_count=0
        ),
    )
    assert d_wd.renewal_count == 0
    assert d_wd.wind_down is True
    assert d_wd.expired is False

    # Scenario C: Healthy long task reaching 2nd renewal emits milestone_check without pausing renewal.
    ctrl_mile = TurnDeadlineController(1200.0, started_at=0.0, has_parent=True)
    d_r1 = ctrl_mile.evaluate(
        1000.0, TurnProgressSnapshot(last_activity_at=995.0, efficiency_state="healthy")
    )
    assert d_r1.renewal_count == 1 and d_r1.parent_advisory_kind is None
    d_r2 = ctrl_mile.evaluate(
        1600.0, TurnProgressSnapshot(last_activity_at=1595.0, efficiency_state="healthy")
    )
    assert d_r2.renewal_count == 2 and d_r2.parent_advisory_kind == "milestone_check"
    assert d_r2.pause_auto_renew is False


# ── 3. ChatMessageInbox subagent_advisory in-flight injection & recovery withdrawal ──


@pytest.mark.asyncio
async def test_subagent_advisory_inbox_injection_and_recovery_withdrawal(tmp_path: Path) -> None:
    delivered: List[ChatMessageEnvelope] = []
    allow_submit = asyncio.Event()

    def target_fn(tab_id: str) -> InboxTarget:
        return InboxTarget("inc-1", None, None)

    async def submit_fn(item: ChatMessageEnvelope, before_delivery: Any) -> None:
        if not allow_submit.is_set():
            from claude_hub.services.chat_message_inbox import InboxError

            raise InboxError(409, "Waiting for current Chat turn")
        before_delivery()
        delivered.append(item)

    async def evidence_fn(item: ChatMessageEnvelope) -> InboxEvidence:
        return InboxEvidence("absent")

    inbox = ChatMessageInbox(tmp_path / "chat_messages.json", target_fn, submit_fn, evidence_fn)

    # Enqueue advisory while parent is blocked -> stays queued/waiting.
    receipt = await chat_messages.enqueue_subagent_advisory(
        "parent-tab",
        subagent_id="sa-1",
        subagent_name="Worker-1",
        turn_id="turn-1",
        source_tab_id="child-tab",
        call_id="adv-call-1",
        message="[Sub-agent efficiency advisory] stuck in error_loop",
        label="Advisory: Worker-1 (error_loop)",
        advisory_kind="inefficiency_alert",
        reason="error_loop",
        inbox=inbox,
    )
    assert receipt.kind == "subagent_advisory"
    assert receipt.subagent_id == "sa-1"

    # Subagent recovers before parent consumes advisory -> withdraw cleanly!
    retired = await chat_messages.retire_subagent_advisory(
        "parent-tab",
        subagent_id="sa-1",
        turn_id="turn-1",
        reason="subagent_recovered",
        inbox=inbox,
    )
    assert retired == 1
    stored = inbox.messages[receipt.message_id]
    assert stored.state == "cancelled"
    assert stored.turn_metadata.get("advisory_status") == "superseded/withdrawn"
    assert stored.turn_metadata.get("withdrawn_reason") == "subagent_recovered"

    # Enqueue a second advisory and allow delivery -> pumped as kind="subagent_advisory".
    allow_submit.set()
    receipt2 = await chat_messages.enqueue_subagent_advisory(
        "parent-tab",
        subagent_id="sa-2",
        subagent_name="Worker-2",
        turn_id="turn-2",
        source_tab_id="child-tab-2",
        call_id="adv-call-2",
        message="[Sub-agent efficiency advisory] stuck in polling_blocked",
        label="Advisory: Worker-2 (polling_blocked)",
        advisory_kind="inefficiency_alert",
        reason="polling_blocked",
        inbox=inbox,
    )
    await inbox.pump("parent-tab")
    assert len(delivered) == 1
    assert delivered[0].message_id == receipt2.message_id
    assert delivered[0].kind == "subagent_advisory"


@pytest.mark.asyncio
async def test_messages_submit_marks_subagent_advisory_injectable_and_sends_inject_delivery() -> (
    None
):
    """Verifies messages._submit treats subagent_advisory as injectable (delivery='inject')."""
    now = datetime.now(timezone.utc)
    item = ChatMessageEnvelope(
        kind="subagent_advisory",
        label="Advisory: Worker-X",
        turn_metadata={
            "origin": "hub_message",
            "advisory_status": "pending",
            "hub_message": {
                "actor": "Sub-agent advisory: Worker-X",
                "subagent_id": "sa-x",
                "subagent_name": "Worker-X",
                "subagent_turn_id": "t-x",
                "advisory_kind": "inefficiency_alert",
            },
        },
        message_id="msg-adv-1",
        call_id="call-adv-1",
        tab_id="parent-1",
        turn_id="hub-message-msg-adv-1",
        state="dispatching",
        created_at=now,
        updated_at=now,
        status_url="/api/workspaces/tabs/parent-1/messages/msg-adv-1",
        principal="subagent",
        actor="Sub-agent advisory: Worker-X",
        incarnation="inc-1",
        fingerprint="fp-1",
        message="[Sub-agent efficiency advisory] test",
        sequence=1,
    )

    mock_manager = MagicMock()
    mock_manager.turn_in_flight = AsyncMock(return_value=True)
    mock_manager.can_steer_active_turn_in_place = MagicMock(return_value=True)
    mock_manager.get_tailer = MagicMock(return_value=None)
    mock_manager.send_message = AsyncMock()
    mock_goal_mgr = MagicMock()
    mock_goal_mgr.refresh_current = AsyncMock(return_value=None)
    mock_session = MagicMock(id="terminal-tab-parent-1")

    with (
        patch.object(chat_messages, "_target", return_value=InboxTarget("inc-1", None, None)),
        patch.object(chat_messages, "ensure_chat_runtime", AsyncMock(return_value=True)),
        patch.object(
            chat_messages, "_withdraw_stale_advisory_if_needed", AsyncMock(return_value=None)
        ),
        patch("claude_hub.services.goal_run.get_goal_manager", return_value=mock_goal_mgr),
        patch("claude_hub.api.agent_stream._get_tab_tailer_manager", return_value=mock_manager),
        patch(
            "claude_hub.api.agent_stream._terminal_tab_stream_session", return_value=mock_session
        ),
        patch(
            "claude_hub.api.agent_stream._terminal_tab_session_or_404", return_value=mock_session
        ),
        patch("claude_hub.services.agent_stream.question_answers.answers.guard_input"),
    ):
        await chat_messages._submit(item, lambda: None)

    mock_manager.send_message.assert_awaited_once()
    kwargs = mock_manager.send_message.call_args.kwargs
    assert kwargs["delivery"] == "inject"
    assert kwargs["turn_metadata"]["hub_message"]["subagent_id"] == "sa-x"


# ── 4. SubagentService.steer & extend + API + CLI ────────────────────────


@pytest.mark.asyncio
async def test_subagent_steer_and_extend_service_and_api(tmp_path: Path) -> None:
    turn_gate = asyncio.Event()
    nudges: List[tuple[str, str, str]] = []
    resets: List[str] = []
    retired_calls: List[tuple[str, dict[str, Any]]] = []
    tabs_by_id: Dict[str, TerminalTab] = {}
    nudge_accepted = True

    async def fake_create_tab(**kwargs: Any) -> TerminalTab:
        tid = f"tab-{len(tabs_by_id) + 1}"
        tab = TerminalTab(
            id=tid,
            name=kwargs.get("name", "sub"),
            port=0,
            created_at=datetime.now(timezone.utc),
            is_active=True,
            cwd=kwargs.get("cwd", str(tmp_path)),
            agent_type=kwargs.get("agent_type", AgentType.MASO),
            session_kind=SessionKind.CHAT,
            chat_mode=ChatMode.DEFAULT,
            target=ExecutionTarget.LOCAL,
            solo_mode=True,
            subagent_id=kwargs.get("subagent_id"),
            parent_tab_id=kwargs.get("parent_tab_id"),
        )
        tabs_by_id[tid] = tab
        return tab

    async def fake_run_turn(
        tab_id: str,
        text: str,
        turn_id: str,
        visible: str,
        timeout_seconds: float,
        *,
        deadline_controller: Optional[TurnDeadlineController] = None,
    ) -> str:
        await turn_gate.wait()
        return "done"

    async def fake_nudge(tab_id: str, message: str, turn_id: str) -> bool:
        nudges.append((tab_id, message, turn_id))
        return nudge_accepted

    async def fake_retire(tab_id: str, **kwargs: Any) -> int:
        retired_calls.append((tab_id, kwargs))
        return 1

    runtime = SubagentRuntime(
        create_tab=fake_create_tab,
        run_turn=fake_run_turn,
        archive_tab=AsyncMock(return_value=True),
        get_tab=lambda tid: tabs_by_id.get(tid),
        list_tabs=lambda: list(tabs_by_id.values()),
        resolve_env=lambda _p, env: dict(env),
        nudge_tab=fake_nudge,
        reset_efficiency=lambda tid: resets.append(tid),
        retire_parent_advisory=fake_retire,
        collect_salvage=AsyncMock(return_value=SubagentSalvageDigest(tool_calls_total=2)),
    )
    service = SubagentService(tmp_path / "subagents.json", runtime, archive_grace_seconds=0.0)
    await service.start()
    try:
        parent_tab = await fake_create_tab(name="Parent", cwd=str(tmp_path))
        record, turn = await service.create(
            SubagentCreate(
                prompt="Run deep task",
                cwd=str(tmp_path),
                agent_type=AgentType.MASO,
                parent_tab_id=parent_tab.id,
                timeout_seconds=600.0,
            ),
            created_by="tester@example.com",
        )
        # Simulate escalated state with pause_auto_renew locked.
        ctrl = service._controllers[turn.turn_id]
        ctrl.pause_auto_renew = True
        ctrl.advisory_escalated_at = time.monotonic() - 10.0

        # 1. Steer running subagent -> accepted in flight (NOT 409!), acknowledges & resets tracker!
        steer_res = await service.steer(record.id, "Switch to rg instead of find")
        assert steer_res.delivery == "in_flight"
        assert steer_res.acknowledged is True
        assert turn.advisory_acknowledged is True
        assert turn.advisory_acknowledged_by == "steer"
        assert ctrl.pause_auto_renew is False
        assert len(nudges) == 1 and "Switch to rg" in nudges[0][1]
        assert record.tab_id in resets
        assert len(retired_calls) == 1

        # 2. Extend running subagent by 15 minutes -> grows budget & acknowledges.
        before_budget = ctrl.effective_timeout_seconds
        ext_res = await service.extend(record.id, 15.0, reason="heavy compile in progress")
        assert ext_res.added_minutes == 15.0
        assert ext_res.effective_timeout_seconds >= before_budget + 899.0
        assert ext_res.pause_auto_renew is False
        assert turn.advisory_acknowledged_by == "extend"

        # 3. Fallback when provider does not support native in-flight steer -> queued_boundary
        # keeps still-stuck running turn's renewal lock & efficiency counters intact.
        ctrl.pause_auto_renew = True
        nudge_accepted = False
        q_res = await service.steer(record.id, "Next check logs")
        assert q_res.delivery == "queued_boundary"
        assert q_res.efficiency_reset is False
        assert ctrl.pause_auto_renew is True
        assert len(service._pending_boundary_steers.get(record.id, [])) == 1

        # 4. Verify FastAPI /steer and /extend routes directly.
        app = FastAPI()
        app.include_router(subagents_router)
        app.dependency_overrides[get_current_user] = lambda: User(
            open_id="local", name="Tester", email="tester@example.com"
        )
        set_subagent_service(service)
        try:
            with TestClient(app) as client:
                nudge_accepted = True
                r1 = client.post(
                    f"/api/subagents/{record.id}/steer",
                    json={"message": "Use targeted test"},
                )
                assert r1.status_code == 200, r1.text
                assert r1.json()["delivery"] == "in_flight"

                r2 = client.post(
                    f"/api/subagents/{record.id}/extend",
                    json={"minutes": 10, "reason": "almost done"},
                )
                assert r2.status_code == 200, r2.text
                assert r2.json()["added_minutes"] == 10.0

                r_bad = client.post(
                    f"/api/subagents/{record.id}/extend",
                    json={"minutes": 120},
                )
                assert r_bad.status_code == 422
        finally:
            set_subagent_service(None)

        service._pending_boundary_steers.clear()
        turn_gate.set()
        await asyncio.sleep(0.05)
    finally:
        turn_gate.set()
        await service.stop()


def test_cli_agent_steer_and_extend_use_client_request_directly() -> None:
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = False
    mock_client._request.side_effect = [
        {
            "subagent_id": "sa-99",
            "turn_id": "t-99",
            "delivery": "in_flight",
            "acknowledged": True,
            "efficiency_reset": True,
            "detail": "Delivered in-flight steering instruction.",
        },
        {
            "subagent_id": "sa-99",
            "turn_id": "t-99",
            "added_minutes": 20.0,
            "effective_timeout_seconds": 3900.0,
            "pause_auto_renew": False,
            "acknowledged": True,
            "reason": "long build",
        },
    ]

    runner = CliRunner()
    with (
        patch("claude_hub.cli.main.get_client", return_value=mock_client),
        patch("claude_hub.cli.main.as_json", return_value=False),
    ):
        res_steer = runner.invoke(agent_cli, ["steer", "sa-99", "--message", "Skip full scan"])
        assert res_steer.exit_code == 0, res_steer.output
        assert "steered (in_flight)" in res_steer.output

        res_ext = runner.invoke(
            agent_cli, ["extend", "sa-99", "--minutes", "20", "--reason", "long build"]
        )
        assert res_ext.exit_code == 0, res_ext.output
        assert "extended by 20m" in res_ext.output

        res_bad = runner.invoke(agent_cli, ["extend", "sa-99", "--minutes", "90"])
        assert res_bad.exit_code != 0

    calls = mock_client._request.call_args_list
    assert calls[0].args == ("POST", "/api/subagents/sa-99/steer")
    assert calls[0].kwargs["json"] == {"message": "Skip full scan", "restart_with_salvage": False}
    assert calls[1].args == ("POST", "/api/subagents/sa-99/extend")
    assert calls[1].kwargs["json"] == {"minutes": 20.0, "reason": "long build"}


# ── 5. Main-window 32px banner triggers & 3s timeout fallback context handoff ──


def test_main_chat_banner_trigger_thresholds() -> None:
    # Healthy session -> completely hidden.
    assert (
        evaluate_main_chat_banner(
            EfficiencySnapshot(
                last_call_input_tokens=80_000,
                compaction_count=0,
                avg_recent_step_llm_ms=4_000.0,
                idle_seconds=60.0,
            )
        ).should_show
        is False
    )

    # Trigger 1: >= 140K AND clearly slower step latency.
    b1 = evaluate_main_chat_banner(
        EfficiencySnapshot(
            last_call_input_tokens=145_000,
            avg_recent_step_llm_ms=18_000.0,
            baseline_step_llm_ms=5_000.0,
            idle_seconds=10.0,
        )
    )
    assert b1.should_show is True
    assert b1.reason == "context_heavy_slow"

    # >= 140K alone WITHOUT slow latency stays hidden.
    assert (
        evaluate_main_chat_banner(
            EfficiencySnapshot(
                last_call_input_tokens=145_000,
                avg_recent_step_llm_ms=4_000.0,
                baseline_step_llm_ms=3_500.0,
                idle_seconds=10.0,
            )
        ).should_show
        is False
    )

    # Trigger 2: Idle >= 20m AND >= 100K.
    b2 = evaluate_main_chat_banner(
        EfficiencySnapshot(
            last_call_input_tokens=110_000,
            idle_seconds=25 * 60.0,
            turn_in_flight=False,
        )
    )
    assert b2.should_show is True
    assert b2.reason == "idle_cache_cold"
    assert "110K" in b2.headline

    # Trigger 3: compaction_count >= 2.
    b3 = evaluate_main_chat_banner(
        EfficiencySnapshot(
            last_call_input_tokens=70_000,
            compaction_count=2,
            idle_seconds=30.0,
        )
    )
    assert b3.should_show is True
    assert b3.reason == "compaction_drift"


@pytest.mark.asyncio
async def test_context_handoff_zero_llm_deep_link_header_mask_secrets_and_12kb_cap(
    tmp_path: Path,
) -> None:
    # Prepare a real tiny git repo with a dirty tracked file so git status & diff --stat run.
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    target_file = repo / "app.py"
    target_file.write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    target_file.write_text("print('v2')\nprint('more')\n", encoding="utf-8")

    head_events = [
        _ev(
            AgentStreamEventType.TURN_STARTED,
            {"summary": "Optimize training pipeline with token sk-secret1234567890abcdef"},
            turn_id="t1",
        )
    ]
    tail_events = [
        _ev(AgentStreamEventType.TURN_STARTED, {"summary": "Check latency"}, turn_id="t2"),
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "edit_file", "args": {"path": str(target_file)}},
            turn_id="t2",
            call_id="c-edit",
        ),
        _ev(
            AgentStreamEventType.TURN_COMPLETED,
            {"final_text": "Fixed bottleneck; Bearer abcdef1234567890xyz must stay hidden."},
            turn_id="t2",
        ),
    ]
    running_subs = [
        ActiveSubagentBrief(
            subagent_id="sa-live-1", name="Benchmark worker", status="running", turn_id="st-1"
        )
    ]

    t0 = time.monotonic()
    pkg = await build_handoff_package(
        source_tab_id="tab-src",
        source_tab_name="Main Dev",
        cwd=str(repo),
        head_events=head_events,
        tail_events=tail_events,
        running_subagents=running_subs,
        extra_instruction="优先验证 FP8 算子吞吐" + ("，附加背景说明" * 1200),
        origin="http://localhost:8173",
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.25
    assert pkg.summary_mode == "deterministic"
    assert pkg.draft_bytes <= HANDOFF_MAX_BYTES
    # Starts with the upgraded Copy Link deep link header
    assert pkg.draft_text.splitlines()[0] == "http://localhost:8173/?tab=tab-src"
    assert "claude-hub tab history tab-src" in pkg.draft_text
    assert "/api/workspaces/tabs/tab-src/stream/digest" in pkg.draft_text
    assert (
        "/api/workspaces/tabs/tab-src/stream/events?since_sequence=-1&limit=5000" in pkg.draft_text
    )
    # Secrets redacted
    assert "sk-secret1234567890abcdef" not in pkg.draft_text
    assert "Bearer abcdef1234567890xyz" not in pkg.draft_text
    assert "[REDACTED]" in pkg.draft_text
    assert "app.py" in pkg.draft_text
    assert "sa-live-1" in pkg.draft_text
    # Ends with the actionable closing instruction so cursor sits at the end
    expected_closing = handoff_closing_instruction("tab-src")
    assert pkg.draft_text.endswith(expected_closing)

    share_header = build_tab_share_text("tab-src", origin="http://localhost:8173")
    assert share_header.splitlines()[0] == "http://localhost:8173/?tab=tab-src"
    assert "claude-hub tab history tab-src" in share_header

    assert handoff_tab_name("Main Dev") == "Main Dev (续)"
    assert handoff_tab_name("Main Dev (续)") == "Main Dev (续 2)"
    assert handoff_tab_name("Main Dev (续 2)") == "Main Dev (续 3)"


@pytest.mark.asyncio
async def test_tab_history_digest_sqlite_managed_namespace_turn_and_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifies compact SQLite digest across overview, --turn, --search, and managed workspaces."""
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path))
    from claude_hub.services.agent_stream.store import AgentStreamStore

    # Persist a multi-turn stream under a workspace-managed namespace (ws-prod, ms-chat-1)
    store = AgentStreamStore("ws-prod", "ms-chat-1")
    giant_noise = "RAW_TOOL_LOG_LINE " * 3000  # ~54 KB tool output noise that must be stripped
    stream_events = [
        _ev(
            AgentStreamEventType.STATUS,
            {
                "provider_status": "context_condensed",
                "summary": "Early turns initialized database schema with key sk-oldsecret9999999999.",
            },
            turn_id="t0",
            seq=1,
        ),
        _ev(
            AgentStreamEventType.TURN_STARTED,
            {"summary": "Turn 1: audit query latency on user table"},
            turn_id="t1",
            seq=2,
        ),
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "run_command", "args": {"command": "explain analyze select * from users"}},
            turn_id="t1",
            call_id="call-1",
            seq=3,
        ),
        _ev(
            AgentStreamEventType.TOOL_CALL_COMPLETED,
            {"name": "run_command", "status": "completed", "result": giant_noise},
            turn_id="t1",
            call_id="call-1",
            seq=4,
        ),
        _ev(
            AgentStreamEventType.TURN_COMPLETED,
            {
                "assistant_text": "Turn 1 conclusion: missing composite index on (tenant_id, created_at)."
            },
            turn_id="t1",
            seq=5,
        ),
        _ev(
            AgentStreamEventType.TURN_STARTED,
            {"summary": "Turn 2: add migration and run benchmark"},
            turn_id="t2",
            seq=6,
        ),
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "edit_file", "args": {"path": "/repo/migrations/002_idx.sql"}},
            turn_id="t2",
            call_id="call-2",
            seq=7,
        ),
        _ev(
            AgentStreamEventType.TOOL_CALL_COMPLETED,
            {
                "name": "edit_file",
                "status": "completed",
                "result": "Updated migration with Bearer secret_migration_token_123456",
            },
            turn_id="t2",
            call_id="call-2",
            seq=8,
        ),
        _ev(
            AgentStreamEventType.TURN_COMPLETED,
            {"assistant_text": "Turn 2 conclusion: p99 latency dropped from 420ms to 11ms."},
            turn_id="t2",
            seq=9,
        ),
    ]
    await store.replace_all(stream_events)

    # 1. Overview mode: includes compaction summary, all turns' Q&A, edited files, strips 54KB tool noise.
    overview = await build_tab_history_digest(
        tab_id="tab-managed-1",
        tab_name="DB Latency",
        stream_namespace=("ws-prod", "ms-chat-1"),
    )
    assert overview.mode == "overview"
    assert overview.total_turns == 2
    assert overview.matched_turns == 2
    assert overview.compaction_summary is not None
    assert "Early turns initialized database schema" in overview.compaction_summary
    assert "sk-oldsecret9999999999" not in overview.compaction_summary
    assert "RAW_TOOL_LOG_LINE" not in overview.markdown
    assert "/repo/migrations/002_idx.sql" in overview.edited_files
    assert overview.digest_bytes <= DIGEST_MAX_BYTES

    # 2. Turn deep-dive (--turn 2): includes tool_summaries for turn 2 with secrets redacted.
    turn2 = await build_tab_history_digest(
        tab_id="tab-managed-1",
        tab_name="DB Latency",
        stream_namespace=("ws-prod", "ms-chat-1"),
        turn=2,
    )
    assert turn2.mode == "turn"
    assert turn2.matched_turns == 1
    assert turn2.turns[0].turn_number == 2
    assert len(turn2.turns[0].tool_summaries) == 1
    assert "edit_file" in turn2.turns[0].tool_summaries[0]
    assert "/repo/migrations/002_idx.sql" in turn2.turns[0].tool_summaries[0]
    assert "secret_migration_token_123456" not in turn2.turns[0].tool_summaries[0]
    assert "p99 latency dropped" in turn2.markdown

    # 3. Keyword search (--search "420ms"): matches only Turn 2 and preserves turn_number=2.
    searched = await build_tab_history_digest(
        tab_id="tab-managed-1",
        tab_name="DB Latency",
        stream_namespace=("ws-prod", "ms-chat-1"),
        search="420ms",
    )
    assert searched.mode == "search"
    assert searched.matched_turns == 1
    assert searched.turns[0].turn_number == 2
    assert "420ms" in searched.turns[0].assistant_text


def test_tabs_efficiency_history_and_handoff_new_tab_api_and_cli_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path))
    from claude_hub.services.agent_stream.store import AgentStreamStore

    # Seed SQLite stream for both a regular Chat tab (tab-old) and a workspace-managed Chat tab (tab-ws).
    store_old = AgentStreamStore("terminal-tabs", "terminal-tab-tab-old")
    asyncio.run(
        store_old.replace_all(
            [
                _ev(
                    AgentStreamEventType.TURN_STARTED,
                    {"summary": "Investigate H20 memory spike"},
                    turn_id="t1",
                    seq=1,
                ),
                _ev(
                    AgentStreamEventType.TURN_COMPLETED,
                    {"assistant_text": "Found cublas workspace allocation at M=63."},
                    turn_id="t1",
                    seq=2,
                ),
            ]
        )
    )
    store_ws = AgentStreamStore("ws-123", "ms-456")
    asyncio.run(
        store_ws.replace_all(
            [
                _ev(
                    AgentStreamEventType.TURN_STARTED,
                    {"summary": "Managed workspace goal"},
                    turn_id="tw1",
                    seq=1,
                ),
                _ev(
                    AgentStreamEventType.TURN_COMPLETED,
                    {"assistant_text": "Managed workspace conclusion verified."},
                    turn_id="tw1",
                    seq=2,
                ),
            ]
        )
    )

    source_tab = TerminalTab(
        id="tab-old",
        name="Perf Tuning",
        port=0,
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        is_active=True,
        cwd=str(tmp_path),
        agent_type=AgentType.MASO,
        session_kind=SessionKind.CHAT,
        chat_mode=ChatMode.DEFAULT,
        target=ExecutionTarget.LOCAL,
        solo_mode=True,
        env={"MASO_MODEL": "claude-opus-4"},
        agent_session_id="old-provider-conv-123",
        agent_session_id_verified=True,
    )
    managed_tab = TerminalTab(
        id="tab-ws",
        name="Managed Chat",
        port=0,
        created_at=datetime.now(timezone.utc) - timedelta(minutes=40),
        is_active=True,
        cwd=str(tmp_path),
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        chat_mode=ChatMode.DEFAULT,
        target=ExecutionTarget.LOCAL,
        solo_mode=True,
        workspace_id="ws-123",
        managed_session_id="ms-456",
    )
    tabs_map = {"tab-old": source_tab, "tab-ws": managed_tab}
    created_calls: List[Dict[str, Any]] = []

    async def fake_create_tab(**kwargs: Any) -> TerminalTab:
        created_calls.append(kwargs)
        return TerminalTab(
            id="tab-new",
            name=kwargs["name"],
            port=0,
            created_at=datetime.now(timezone.utc),
            is_active=True,
            cwd=kwargs["cwd"],
            agent_type=kwargs["agent_type"],
            session_kind=kwargs["session_kind"],
            chat_mode=kwargs["chat_mode"],
            target=kwargs["target"],
            solo_mode=kwargs["solo_mode"],
            env=kwargs["env"],
            agent_session_id=kwargs.get("agent_session_id"),
        )

    fake_tracker = LiveEfficiencyTracker(
        session_id="terminal-tab-tab-old", tab_id="tab-old", agent_type="maso"
    )
    fake_tracker.record_single_call_usage(150_000, now_mono=10.0, now_wall=time.time() - 1800.0)
    fake_tracker.last_turn_completed_wall_at = time.time() - 1800.0
    fake_transport = MagicMock()
    fake_transport.efficiency_snapshot = fake_tracker.snapshot
    fake_tailer = MagicMock(native_transport=fake_transport)
    fake_tailer_mgr = MagicMock()
    fake_tailer_mgr.get_tailer = MagicMock(return_value=fake_tailer)

    from claude_hub.api.agent_stream import router as agent_stream_router

    app = FastAPI()
    app.include_router(tabs_router)
    app.include_router(agent_stream_router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="local", name="Tester", email="tester@example.com"
    )

    with (
        patch(
            "claude_hub.api.tabs.ttyd_manager.get_tab",
            side_effect=lambda tid: tabs_map.get(tid),
        ),
        patch("claude_hub.api.tabs.ttyd_manager.create_tab", side_effect=fake_create_tab),
        patch("claude_hub.api.tabs._get_tab_tailer_manager", return_value=fake_tailer_mgr),
        patch("claude_hub.api.tabs._attach_display_workspaces", AsyncMock()),
    ):
        with TestClient(app) as client:
            r_eff = client.get("/api/tabs/tab-old/efficiency")
            assert r_eff.status_code == 200, r_eff.text
            eff_body = r_eff.json()
            assert eff_body["banner"]["should_show"] is True
            assert eff_body["banner"]["reason"] == "idle_cache_cold"
            assert eff_body["banner"]["cta_label"] == "开新窗接力"
            assert eff_body["snapshot"]["last_call_input_tokens"] == 150_000

            # GET /api/tabs/{id}/history and /api/workspaces/tabs/{id}/stream/digest
            r_hist = client.get("/api/tabs/tab-old/history")
            assert r_hist.status_code == 200, r_hist.text
            hist_body = r_hist.json()
            assert hist_body["total_turns"] == 1
            assert "cublas workspace" in hist_body["markdown"]

            r_stream_digest = client.get("/api/workspaces/tabs/tab-old/stream/digest")
            assert r_stream_digest.status_code == 200, r_stream_digest.text
            assert r_stream_digest.json()["markdown"] == hist_body["markdown"]

            r_hist_turn = client.get("/api/tabs/tab-old/history?turn=1")
            assert r_hist_turn.status_code == 200
            assert r_hist_turn.json()["mode"] == "turn"

            r_hist_search = client.get("/api/tabs/tab-old/history?search=cublas")
            assert r_hist_search.status_code == 200
            assert r_hist_search.json()["matched_turns"] == 1

            # GET /api/tabs/{id}/history & /stream/digest for workspace-managed Chat tab (tab_stream_identity)
            r_hist_ws = client.get("/api/tabs/tab-ws/history")
            assert r_hist_ws.status_code == 200, r_hist_ws.text
            ws_body = r_hist_ws.json()
            assert ws_body["workspace_id"] == "ws-123"
            assert ws_body["stream_session_id"] == "ms-456"
            assert "Managed workspace conclusion verified." in ws_body["markdown"]

            r_ws_digest = client.get("/api/workspaces/tabs/tab-ws/stream/digest?search=verified")
            assert r_ws_digest.status_code == 200, r_ws_digest.text
            assert r_ws_digest.json()["matched_turns"] == 1

            # POST /api/tabs/{id}/handoff-new-tab (<0.2s deterministic with Copy Link header)
            r_handoff = client.post(
                "/api/tabs/tab-old/handoff-new-tab",
                json={},
            )
            assert r_handoff.status_code == 201, r_handoff.text
            h_body = r_handoff.json()
            assert h_body["tab"]["id"] == "tab-new"
            assert h_body["tab"]["name"] == "Perf Tuning (续)"
            assert h_body["tab"]["agent_session_id"] is None  # Brand-new clean conversation!
            assert h_body["predecessor_tab_id"] == "tab-old"
            assert h_body["summary_mode"] == "deterministic"
            assert h_body["draft_bytes"] <= HANDOFF_MAX_BYTES
            assert "claude-hub tab history tab-old" in h_body["draft_text"]
            assert h_body["draft_text"].endswith(handoff_closing_instruction("tab-old"))
            assert created_calls[0]["agent_session_id"] is None
            assert created_calls[0]["env"] == {"MASO_MODEL": "claude-opus-4"}

            # Bidirectional handoff links persisted cleanly.
            assert get_handoff_links("tab-new")["predecessor_tab_id"] == "tab-old"
            assert "tab-new" in get_handoff_links("tab-old")["successor_tab_ids"]

            # Verify CLI `claude-hub tab history` command (overview, --turn, --search)
            mock_cli_client = MagicMock()
            mock_cli_client.__enter__.return_value = mock_cli_client
            mock_cli_client.__exit__.return_value = False
            mock_cli_client._request.side_effect = [
                hist_body,
                r_hist_turn.json(),
                r_hist_search.json(),
            ]
            runner = CliRunner()
            with (
                patch("claude_hub.cli.main.get_client", return_value=mock_cli_client),
                patch("claude_hub.cli.main.as_json", return_value=False),
            ):
                res1 = runner.invoke(tab_cli, ["history", "tab-old"])
                assert res1.exit_code == 0, res1.output
                assert "cublas workspace" in res1.output

                res2 = runner.invoke(tab_cli, ["history", "tab-old", "--turn", "1"])
                assert res2.exit_code == 0, res2.output

                res3 = runner.invoke(tab_cli, ["history", "tab-old", "--search", "cublas"])
                assert res3.exit_code == 0, res3.output

                res_bad = runner.invoke(tab_cli, ["history", "tab-old", "--turn", "0"])
                assert res_bad.exit_code != 0

            cli_calls = mock_cli_client._request.call_args_list
            assert cli_calls[0].args == ("GET", "/api/tabs/tab-old/history")
            assert cli_calls[0].kwargs["params"] is None
            assert cli_calls[1].kwargs["params"] == {"turn": 1}
            assert cli_calls[2].kwargs["params"] == {"search": "cublas"}


def test_hydrate_snapshot_from_events_handles_cold_idle_tab_without_inflating_tokens() -> None:
    t_old = datetime.now(timezone.utc) - timedelta(minutes=30)
    events = [
        _ev(
            AgentStreamEventType.TURN_STARTED,
            {"summary": "turn 0"},
            turn_id="t0",
            created_at=t_old - timedelta(minutes=2),
            seq=1,
        ),
        _ev(
            AgentStreamEventType.TURN_COMPLETED,
            {"usage": {"input": 170_000, "last_call_input_tokens": 170_000, "cached": 140_000}},
            turn_id="t0",
            created_at=t_old - timedelta(minutes=1),
            seq=2,
        ),
        _ev(
            AgentStreamEventType.TURN_STARTED,
            {"summary": "hello"},
            turn_id="t1",
            created_at=t_old,
            seq=3,
        ),
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "read_file"},
            turn_id="t1",
            call_id="c1",
            created_at=t_old + timedelta(seconds=2),
            seq=4,
        ),
        _ev(
            AgentStreamEventType.TOOL_CALL_COMPLETED,
            {"status": "completed"},
            turn_id="t1",
            call_id="c1",
            created_at=t_old + timedelta(seconds=3),
            seq=5,
        ),
        _ev(
            AgentStreamEventType.STATUS,
            {"provider_status": "context_condensed"},
            turn_id="t1",
            created_at=t_old + timedelta(seconds=5),
            seq=6,
        ),
        _ev(
            AgentStreamEventType.TURN_COMPLETED,
            {"usage": {"input": 300_000, "last_call_input_tokens": 115_000, "cached": 250_000}},
            turn_id="t1",
            created_at=t_old + timedelta(seconds=10),
            seq=7,
        ),
    ]
    snap = hydrate_snapshot_from_events(events)
    assert snap.last_call_input_tokens == 115_000
    assert snap.compaction_count == 1
    assert snap.idle_seconds >= 25 * 60.0
    assert snap.last_activity_wall_at is not None
    assert snap.cache_ttl_seconds == 1200.0
    banner = evaluate_main_chat_banner(snap)
    assert banner.should_show is True
    assert banner.reason == "idle_cache_cold"


# ── 6. Review regression tests (P0/P1/P2 invariants) ─────────────────────


@pytest.mark.asyncio
async def test_tier1_nudge_does_not_reset_efficiency_tracker_so_tier2_still_fires() -> None:
    """Regression for P0 #1: Tier-1 nudge_active_turn must preserve pathological state."""
    from claude_hub.models import ManagedSession, ManagedSessionStatus, WorkspaceSessionRole
    from claude_hub.services.agent_stream.providers.session import SessionCore

    class _FakeSteerableSession(SessionCore):
        @property
        def supports_active_steering(self) -> bool:
            return True

        @property
        def _runtime(self) -> Any:
            return MagicMock()

        def _build_command(self) -> List[str]:
            return ["echo"]

        async def start(self) -> None:
            self._started = True

        async def stop(self) -> None:
            self._started = False

        def _invalidate_stdout_stream(self) -> None:
            pass

        async def _terminate_process(self, *, reason: str = "unspecified") -> None:
            pass

        steered_messages: List[str]

        async def _send_text(self, text: str) -> None:
            pass

        async def _steer_text(self, text: str) -> bool:
            self.steered_messages.append(text)
            return True

    now_utc = datetime.now(timezone.utc)
    ms = ManagedSession(
        id="terminal-tab-t-p0",
        workspace_id="terminal-tabs",
        tab_id="t-p0",
        title="sub",
        role=next(iter(WorkspaceSessionRole)),
        status=next(iter(ManagedSessionStatus)),
        workspace_path="/tmp",
        tmux_session="tmux-p0",
        agent_type=AgentType.MASO,
        session_kind=SessionKind.CHAT,
        created_at=now_utc,
        updated_at=now_utc,
    )
    transport = _FakeSteerableSession(ms)
    transport.steered_messages = []
    transport._begin_turn()

    # Drive 3 identical calls -> exact_repeat.
    for i in range(3):
        transport.observe_efficiency_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_STARTED,
                {"name": "read_file", "args": {"path": "/a.py", "start_line": 1, "end_line": 10}},
                call_id=f"c{i}",
            )
        )
        transport.observe_efficiency_event(
            _ev(AgentStreamEventType.TOOL_CALL_COMPLETED, {"status": "completed"}, call_id=f"c{i}")
        )
    assert transport.efficiency_snapshot().efficiency_state == "exact_repeat"

    # Tier-1 internal nudge passes reset_efficiency=False & skip_prefixes=True.
    accepted = await transport.steer_active_turn(
        "Tier-1 self-check", [], reset_efficiency=False, skip_prefixes=True
    )
    assert accepted is True
    # Pathological state MUST remain intact so 120s observation can escalate to Tier-2!
    assert transport.efficiency_snapshot().efficiency_state == "exact_repeat"

    # Explicit user/parent steer (reset_efficiency=True) DOES reset the tracker.
    accepted_parent = await transport.steer_active_turn(
        "Parent instruction", [], reset_efficiency=True, skip_prefixes=True
    )
    assert accepted_parent is True
    assert transport.efficiency_snapshot().efficiency_state == "healthy"


@pytest.mark.asyncio
async def test_subagent_advisory_does_not_call_resume_for_subagent_on_waiting_goal() -> None:
    """Regression for P0 #3: subagent_advisory must not falsely wake WAITING_SUBAGENTS Goal."""
    now = datetime.now(timezone.utc)
    item = ChatMessageEnvelope(
        kind="subagent_advisory",
        label="Advisory: Worker-Goal",
        turn_metadata={
            "origin": "hub_message",
            "advisory_status": "pending",
            "hub_message": {
                "actor": "Sub-agent advisory: Worker-Goal",
                "subagent_id": "sa-g",
                "subagent_name": "Worker-Goal",
                "subagent_turn_id": "t-g",
                "advisory_kind": "inefficiency_alert",
            },
        },
        message_id="msg-adv-goal",
        call_id="call-adv-goal",
        tab_id="parent-goal",
        turn_id="hub-message-msg-adv-goal",
        state="dispatching",
        created_at=now,
        updated_at=now,
        status_url="/api/workspaces/tabs/parent-goal/messages/msg-adv-goal",
        principal="subagent",
        actor="Sub-agent advisory: Worker-Goal",
        incarnation="inc-1",
        fingerprint="fp-g",
        message="[Sub-agent efficiency advisory] child stuck",
        sequence=1,
    )
    fake_goal = MagicMock()
    fake_goal.id = "goal-1"
    fake_goal.execution_owner = "hub_managed"
    fake_goal.status.value = "blocked"
    fake_goal.dispatch_state.value = "idle"
    fake_goal.strict_review_in_progress = False
    fake_goal.resume_after_turn = False

    mock_goal_mgr = MagicMock()
    mock_goal_mgr.refresh_current = AsyncMock(return_value=fake_goal)
    mock_goal_mgr.resume_for_subagent = AsyncMock()
    mock_manager = MagicMock()
    mock_manager.turn_in_flight = AsyncMock(return_value=False)
    mock_manager.get_tailer = MagicMock(return_value=None)
    mock_manager.send_message = AsyncMock()
    mock_session = MagicMock(id="terminal-tab-parent-goal")

    with (
        patch.object(chat_messages, "_target", return_value=InboxTarget("inc-1", None, None)),
        patch.object(chat_messages, "ensure_chat_runtime", AsyncMock(return_value=True)),
        patch.object(
            chat_messages, "_withdraw_stale_advisory_if_needed", AsyncMock(return_value=None)
        ),
        patch("claude_hub.services.goal_run.get_goal_manager", return_value=mock_goal_mgr),
        patch("claude_hub.services.goal_run.policy.goal_waits_for_subagents", return_value=True),
        patch(
            "claude_hub.services.goal_run.policy.goal_blocks_for_plan_approval", return_value=False
        ),
        patch(
            "claude_hub.services.goal_run.policy.goal_blocks_for_review_decision",
            return_value=False,
        ),
        patch("claude_hub.api.agent_stream._get_tab_tailer_manager", return_value=mock_manager),
        patch(
            "claude_hub.api.agent_stream._terminal_tab_stream_session", return_value=mock_session
        ),
        patch(
            "claude_hub.api.agent_stream._terminal_tab_session_or_404", return_value=mock_session
        ),
        patch("claude_hub.services.agent_stream.question_answers.answers.guard_input"),
    ):
        await chat_messages._submit(item, lambda: None)

    mock_goal_mgr.resume_for_subagent.assert_not_awaited()
    mock_manager.send_message.assert_awaited_once()
    assert (
        "[Sub-agent efficiency advisory] child stuck" in mock_manager.send_message.call_args.args[1]
    )


def test_review_fixes_antigravity_compaction_latch_failed_condense_and_apply_patch() -> None:
    """Regression for P1 #7 & P2 #9: Antigravity step_update, compaction latch, apply_patch."""
    # 1. Antigravity uses `step_update` key (ignoring subagent steps).
    tr_agy = LiveEfficiencyTracker(session_id="agy", agent_type="antigravity")
    tr_agy.observe_raw_record(
        {
            "event": "step_update",
            "step_update": {"usage": {"input_tokens": 30_000, "cache_read_tokens": 90_000}},
        },
        now_mono=1.0,
    )
    assert tr_agy.last_call_input_tokens == 120_000

    # 2. Explicit compaction + post-compaction drop >20s later MUST count ONCE (not twice!).
    tr_cmp = LiveEfficiencyTracker(session_id="cmp", agent_type="maso")
    tr_cmp.record_single_call_usage(160_000, now_mono=10.0)
    # Failed MASO condensation must NOT increment compaction_count.
    tr_cmp.observe_event(
        _ev(
            AgentStreamEventType.STATUS,
            {"provider_status": "context_condensed", "text": "Context condensation failed"},
        ),
        now_mono=15.0,
    )
    assert tr_cmp.compaction_count == 0
    # Real condensation stays pending until the post-compaction drop confirms >=15% AND >=15K,
    # then increments ONCE (never double-counted even when drop arrives >20s later).
    tr_cmp.observe_event(
        _ev(
            AgentStreamEventType.STATUS,
            {"provider_status": "context_condensed", "text": "Context condensed"},
        ),
        now_mono=20.0,
    )
    assert tr_cmp.compaction_count == 0
    tr_cmp.record_single_call_usage(70_000, now_mono=55.0)
    assert tr_cmp.compaction_count == 1

    # 3. Hydrated Claude/Codex tabs with explicit last_call_input_tokens detect drop compactions.
    t0 = datetime.now(timezone.utc) - timedelta(minutes=5)
    hyd_events = [
        _ev(
            AgentStreamEventType.TURN_COMPLETED,
            {"usage": {"last_call_input_tokens": 160_000}},
            turn_id="t1",
            created_at=t0,
        ),
        _ev(
            AgentStreamEventType.TURN_COMPLETED,
            {"usage": {"last_call_input_tokens": 75_000}},
            turn_id="t2",
            created_at=t0 + timedelta(minutes=1),
        ),
        _ev(
            AgentStreamEventType.TURN_COMPLETED,
            {"usage": {"last_call_input_tokens": 170_000}},
            turn_id="t3",
            created_at=t0 + timedelta(minutes=2),
        ),
        _ev(
            AgentStreamEventType.TURN_COMPLETED,
            {"usage": {"last_call_input_tokens": 80_000}},
            turn_id="t4",
            created_at=t0 + timedelta(minutes=3),
        ),
    ]
    hyd_snap = hydrate_snapshot_from_events(hyd_events)
    assert hyd_snap.compaction_count == 2

    # 4. Codex apply_patch (no file_path arg) clears read cache & resets error_loop.
    tr_patch = LiveEfficiencyTracker(
        session_id="patch", agent_type="codex", nudge_cooldown_seconds=0.0
    )
    tr_patch.on_turn_started(now_mono=0.0, now_wall=100.0)
    tr_patch.observe_event(
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "read_file", "args": {"path": "/a.py", "start_line": 1, "end_line": 50}},
            call_id="r1",
        ),
        now_mono=1.0,
    )
    tr_patch.observe_event(
        _ev(AgentStreamEventType.TOOL_CALL_COMPLETED, {"status": "completed"}, call_id="r1"),
        now_mono=2.0,
    )
    tr_patch.observe_event(
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "apply_patch", "args": {"patch": "*** Begin Patch\n..."}},
            call_id="ap1",
        ),
        now_mono=3.0,
    )
    tr_patch.observe_event(
        _ev(AgentStreamEventType.TOOL_CALL_COMPLETED, {"status": "completed"}, call_id="ap1"),
        now_mono=4.0,
    )
    nudge_after_patch = tr_patch.observe_event(
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "read_file", "args": {"path": "/a.py", "start_line": 1, "end_line": 50}},
            call_id="r2",
        ),
        now_mono=5.0,
    )
    assert nudge_after_patch is None

    # 5. TurnDeadlineController does not withdraw + re-issue Tier-1 in the same tick.
    ctrl = TurnDeadlineController(1200.0, started_at=0.0, has_parent=True)
    d1 = ctrl.evaluate(
        100.0,
        TurnProgressSnapshot(
            last_activity_at=99.0, efficiency_state="error_loop", novel_progress_count=1
        ),
    )
    assert d1.self_nudge_prompt is not None
    d2 = ctrl.evaluate(
        130.0,
        TurnProgressSnapshot(
            last_activity_at=129.0, efficiency_state="error_loop", novel_progress_count=2
        ),
    )
    assert d2.self_nudge_prompt is None  # Did not spam a second Tier-1 nudge on same tick!


# ── 7. P0 + P1: Indexed projection, anti-2x normalization, median TTFT, 4-state banner ──


@pytest.mark.asyncio
async def test_p0_1_indexed_efficiency_projection_avoids_conversation_tail_inflation_and_freeze(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-1: store.read_efficiency_projection uses stream_kind + index count(*), never read_conversation_tail."""
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path))
    from claude_hub.services.agent_stream.store import AgentStreamStore

    store = AgentStreamStore("terminal-tabs", "terminal-tab-proj-1")
    t0 = datetime.now(timezone.utc) - timedelta(minutes=30)
    events: List[AgentStreamEvent] = []
    seq = 0
    # Turn 1: 40 ordinary read_file calls (stripped by read_conversation_tail) and 10M cumulative input,
    # spanning 268 seconds total (which previously froze as 268s/step on hydration).
    events.append(
        _ev(
            AgentStreamEventType.TURN_STARTED,
            {"summary": "audit 40 files"},
            turn_id="t1",
            created_at=t0,
            seq=(seq := seq + 1),
        )
    )
    big_blob = "X" * 16_000
    for i in range(40):
        events.append(
            _ev(
                AgentStreamEventType.TOOL_CALL_STARTED,
                {"name": "read_file", "args": {"path": f"/repo/f{i}.py"}},
                turn_id="t1",
                call_id=f"c-{i}",
                created_at=t0 + timedelta(seconds=2 + i * 6),
                seq=(seq := seq + 1),
            )
        )
        events.append(
            _ev(
                AgentStreamEventType.TOOL_CALL_COMPLETED,
                {"name": "read_file", "status": "completed", "result": big_blob},
                turn_id="t1",
                call_id=f"c-{i}",
                created_at=t0 + timedelta(seconds=4 + i * 6),
                seq=(seq := seq + 1),
            )
        )
    events.append(
        _ev(
            AgentStreamEventType.TURN_COMPLETED,
            {
                "status": "completed",
                "usage": {"input": 10_250_000, "cached": 9_500_000},
            },
            turn_id="t1",
            created_at=t0 + timedelta(seconds=268),
            seq=(seq := seq + 1),
        )
    )
    await store.replace_all(events)

    # Confirm read_conversation_tail strips ordinary tool calls, whereas read_efficiency_projection
    # preserves exact pure-index tool_starts_by_turn and strips giant tool results.
    conv_tail = await store.read_conversation_tail(before_sequence=None, limit=250, compact=True)
    assert not any(ev.type == AgentStreamEventType.TOOL_CALL_STARTED for ev in conv_tail.events)

    proj = await store.read_efficiency_projection()
    assert proj.tool_starts_by_turn["t1"] == 40
    for ev in proj.events:
        if ev.type == AgentStreamEventType.TOOL_CALL_COMPLETED:
            assert "result" not in ev.payload

    hydrated = hydrate_snapshot_from_events(
        proj.events,
        tool_starts_by_turn=proj.tool_starts_by_turn,
        agent_type="maso",
    )
    # 10,250,000 // (40 + 1) = 250,000 (never inflated to 10.25M!)
    assert hydrated.last_call_input_tokens == 250_000
    # Step latency reflects ~4s gaps between tool completions and next starts, NOT 268s!
    assert hydrated.avg_recent_step_llm_ms is not None
    assert hydrated.avg_recent_step_llm_ms < 10_000.0

    # Turn 2 with persisted effective_compaction_count + recent_step_ttft_ms skips tail tool scan.
    t2 = t0 + timedelta(minutes=10)
    await store.append(
        _ev(
            AgentStreamEventType.TURN_STARTED,
            {"summary": "follow up"},
            turn_id="t2",
            created_at=t2,
            seq=0,
        )
    )
    await store.append(
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "run_command", "args": {"command": "pytest"}},
            turn_id="t2",
            call_id="c-t2",
            created_at=t2 + timedelta(seconds=3),
            seq=0,
        )
    )
    await store.append(
        _ev(
            AgentStreamEventType.TOOL_CALL_COMPLETED,
            {"name": "run_command", "status": "completed", "result": big_blob},
            turn_id="t2",
            call_id="c-t2",
            created_at=t2 + timedelta(seconds=10),
            seq=0,
        )
    )
    await store.append(
        _ev(
            AgentStreamEventType.TURN_COMPLETED,
            {
                "status": "completed",
                "model": "gemini-4-neon-xhigh",
                "usage": {
                    "input": 620_000,
                    "last_call_input_tokens": 310_851,
                    "last_call_cache_hit_ratio": 0.972,
                    "effective_compaction_count": 0,
                    "recent_step_ttft_ms": 3840.8,
                    "baseline_step_ttft_ms": 2851.6,
                },
            },
            turn_id="t2",
            created_at=t2 + timedelta(seconds=14),
            seq=0,
        )
    )
    proj2 = await store.read_efficiency_projection()
    assert not any(ev.type == AgentStreamEventType.TOOL_CALL_COMPLETED for ev in proj2.events)
    hyd2 = hydrate_snapshot_from_events(
        proj2.events,
        tool_starts_by_turn=proj2.tool_starts_by_turn,
        agent_type="antigravity",
    )
    assert hyd2.last_call_input_tokens == 310_851
    assert hyd2.last_call_cache_hit_ratio == pytest.approx(0.972)
    assert hyd2.avg_recent_step_llm_ms == pytest.approx(3840.8)
    assert hyd2.baseline_step_llm_ms == pytest.approx(2851.6)
    assert hyd2.model == "gemini-4-neon-xhigh"


@pytest.mark.asyncio
async def test_p0_2_stamp_turn_efficiency_and_tailer_prewarm_preserve_compactions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-2: 0-tool Turn N doesn't stamp stale Turn N-1; synthetic/usage-less turns create usage dict; tailer prewarm restores compactions."""
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path))
    from claude_hub.models import ManagedSession, ManagedSessionStatus, WorkspaceSessionRole
    from claude_hub.services.agent_stream.base import AgentStreamAdapter
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.agent_stream.tailer import SessionTailer

    tracker = LiveEfficiencyTracker(session_id="s-p02", tab_id="tab-p02", agent_type="claude")
    transport = MagicMock()
    transport.efficiency_tracker = tracker
    transport.efficiency_snapshot = tracker.snapshot
    transport.observe_efficiency_event = tracker.observe_event
    transport.current_model = MagicMock(return_value="claude-opus-4-6")
    transport.turn_in_flight = False

    now_utc = datetime.now(timezone.utc)
    ms = ManagedSession(
        id="s-p02",
        workspace_id="terminal-tabs",
        tab_id="tab-p02",
        title="p02",
        role=next(iter(WorkspaceSessionRole)),
        status=next(iter(ManagedSessionStatus)),
        workspace_path=str(tmp_path),
        tmux_session="tmux-p02",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        created_at=now_utc,
        updated_at=now_utc,
    )
    adapter = MagicMock(spec=AgentStreamAdapter)
    store = AgentStreamStore("terminal-tabs", "s-p02")
    tailer = SessionTailer(
        workspace_id="terminal-tabs",
        session_id="s-p02",
        adapter=adapter,
        session_getter=lambda: ms,
        store=store,
        native_transport=transport,
    )

    # Turn 1: single-call usage observed via raw record + 2 compactions.
    tracker.on_turn_started(now_mono=10.0, now_wall=1000.0)
    tracker.record_single_call_usage(120_000, cache_hit_ratio=0.90, now_mono=11.0, now_wall=1001.0)
    tracker.observe_event(
        _ev(AgentStreamEventType.TEXT_DELTA, {"text": "hi"}),
        now_mono=13.5,
        now_wall=1003.5,
    )
    tracker.record_compaction(now_mono=20.0, explicit=True)
    tracker.record_compaction(now_mono=50.0, explicit=True)

    # Synthetic completion with NO usage dict -> helper constructs dict with all metrics.
    ev_synth = _ev(AgentStreamEventType.TURN_COMPLETED, {"status": "completed"}, turn_id="t1")
    tailer._stamp_turn_efficiency_usage(ev_synth, transport, observe_event=True)
    assert isinstance(ev_synth.payload.get("usage"), dict)
    assert ev_synth.payload["usage"]["last_call_input_tokens"] == 120_000
    assert ev_synth.payload["usage"]["last_call_cache_hit_ratio"] == pytest.approx(0.9)
    assert ev_synth.payload["usage"]["effective_compaction_count"] == 2
    assert ev_synth.payload["usage"]["recent_step_ttft_ms"] == pytest.approx(3500.0)
    assert ev_synth.payload["usage"]["baseline_step_ttft_ms"] == pytest.approx(3500.0)
    await store.append(ev_synth)

    # Turn 2: 0-tool turn where usage only arrives on TURN_COMPLETED (135K) -> must NOT stamp stale 120K!
    tracker.on_turn_started(now_mono=100.0, now_wall=1090.0)
    ev_t2 = _ev(
        AgentStreamEventType.TURN_COMPLETED,
        {"status": "completed", "usage": {"input": 135_000, "cached": 108_000}},
        turn_id="t2",
    )
    tailer._stamp_turn_efficiency_usage(ev_t2, transport, observe_event=True)
    assert ev_t2.payload["usage"]["last_call_input_tokens"] == 135_000
    assert ev_t2.payload["usage"]["last_call_cache_hit_ratio"] == pytest.approx(0.8)
    await store.append(ev_t2)

    # Turn 3: 1-tool turn (2 LLM steps) with NO raw single-call usage -> must NOT fall back to 2-step sum
    # and must NOT stamp Turn 2's stale 135K.
    tracker.on_turn_started(now_mono=200.0, now_wall=1190.0)
    tracker.observe_event(
        _ev(AgentStreamEventType.TOOL_CALL_STARTED, {"name": "read_file"}, call_id="c1"),
        now_mono=202.0,
    )
    tracker.observe_event(
        _ev(AgentStreamEventType.TOOL_CALL_COMPLETED, {"status": "completed"}, call_id="c1"),
        now_mono=203.0,
    )
    ev_t3 = _ev(
        AgentStreamEventType.TURN_COMPLETED,
        {"status": "completed", "usage": {"input": 290_000, "cached": 250_000}},
        turn_id="t3",
    )
    tailer._stamp_turn_efficiency_usage(ev_t3, transport, observe_event=True)
    assert "last_call_input_tokens" not in ev_t3.payload["usage"]
    assert ev_t3.payload["usage"]["effective_compaction_count"] == 2

    # Rebuild tailer with fresh tracker -> prewarm restores compaction_count=2 and 135K watermark!
    fresh_tracker = LiveEfficiencyTracker(session_id="s-p02", tab_id="tab-p02", agent_type="claude")
    fresh_transport = MagicMock()
    fresh_transport.efficiency_tracker = fresh_tracker
    fresh_transport.turn_in_flight = False
    rebuilt_tailer = SessionTailer(
        workspace_id="terminal-tabs",
        session_id="s-p02",
        adapter=adapter,
        session_getter=lambda: ms,
        store=store,
        native_transport=fresh_transport,
    )
    await rebuilt_tailer._prewarm_efficiency_tracker_locked()
    assert fresh_tracker.compaction_count == 2
    assert fresh_tracker.last_call_input_tokens == 135_000
    assert fresh_tracker.baseline_step_llm_ms == pytest.approx(3500.0)
    assert fresh_tracker.saw_single_call_this_turn is False


def test_p0_3_provider_normalization_anti_2x_idempotency_cursor_maso_codex_claude() -> None:
    """P0-3: anti-2x Antigravity, idempotent Cursor/Claude, MASO c1855fff false compactions, Codex/Claude compaction status."""
    from claude_hub.models.agent_stream import normalize_provider_usage
    from claude_hub.services.agent_stream.antigravity_events import _normalize_usage as agy_norm
    from claude_hub.services.agent_stream.base import NormalizeContext
    from claude_hub.services.agent_stream.claude_jsonl import ClaudeJsonlAdapter
    from claude_hub.services.agent_stream.codex_jsonl import CodexJsonlAdapter

    # 1. Antigravity _normalize_usage must NOT double-count cached tokens and stays idempotent.
    agy_u = agy_norm(
        {
            "input_tokens": 8_684,
            "cache_read_tokens": 302_167,
            "cache_creation_tokens": 0,
            "output_tokens": 500,
            "thinking_tokens": 200,
            "total_tokens": 9_184,
        }
    )
    assert agy_u is not None
    assert agy_u["input"] == 310_851
    assert agy_u["cached"] == 302_167
    assert agy_u["total"] == 9_184
    assert normalize_provider_usage(agy_u, "antigravity") == agy_u

    # Antigravity live tracker ignores ACTIVE partial updates and includes cache_creation_tokens.
    tr_agy = LiveEfficiencyTracker(session_id="agy-p03", agent_type="antigravity")
    tr_agy.observe_raw_record(
        {
            "event": "step_update",
            "step_update": {
                "state": "ACTIVE",
                "usage": {"input_tokens": 5_000, "cache_read_tokens": 50_000},
            },
        },
        now_mono=1.0,
    )
    assert tr_agy.last_call_input_tokens is None
    tr_agy.observe_raw_record(
        {
            "event": "step_update",
            "step_update": {
                "state": "DONE",
                "usage": {
                    "input_tokens": 8_000,
                    "cache_read_tokens": 300_000,
                    "cache_creation_tokens": 2_000,
                },
            },
        },
        now_mono=2.0,
    )
    assert tr_agy.last_call_input_tokens == 310_000

    # 2. Cursor low-cache (<=50%) normalization fixes Bug 7a AND re-normalization is strictly idempotent.
    cur_first = normalize_provider_usage(
        {"inputTokens": 700, "cacheReadTokens": 300, "outputTokens": 100},
        "cursor",
    )
    assert cur_first is not None
    assert cur_first["input"] == 1000
    assert cur_first["cached"] == 300
    assert cur_first["total"] == 800
    cur_second = normalize_provider_usage(cur_first, "cursor")
    assert cur_second == cur_first  # Idempotent for session_timing_parser!

    # Claude idempotent re-normalization.
    cl_first = normalize_provider_usage(
        {
            "input_tokens": 700,
            "cache_read_input_tokens": 300,
            "cache_creation_input_tokens": 50,
            "output_tokens": 100,
        },
        "claude",
    )
    assert cl_first is not None and cl_first["input"] == 1050
    assert normalize_provider_usage(cl_first, "claude") == cl_first

    # Cursor stream-json model_call extracts single-call usage; ACP without usage marks metering_unavailable.
    tr_cur = LiveEfficiencyTracker(session_id="cur-1", agent_type="cursor")
    tr_cur.observe_raw_record(
        {
            "type": "usage",
            "subtype": "model_call",
            "inputTokens": 700,
            "cacheReadTokens": 300,
            "outputTokens": 100,
        },
        now_mono=1.0,
    )
    assert tr_cur.last_call_input_tokens == 1000
    assert tr_cur.last_call_cache_hit_ratio == pytest.approx(0.3)

    # Legacy Cursor cumulative transcript (e6299cac): never divide cumulative input or invent compactions.
    t_base = datetime.now(timezone.utc) - timedelta(minutes=5)
    cursor_legacy = [
        _ev(
            AgentStreamEventType.TURN_COMPLETED,
            {"usage": {"input": 1_366_000}},
            turn_id="c1",
            created_at=t_base,
            seq=1,
        ).model_copy(update={"agent_type": AgentType.CURSOR}),
        _ev(
            AgentStreamEventType.TURN_COMPLETED,
            {"usage": {"input": 1_451_000}},
            turn_id="c2",
            created_at=t_base + timedelta(seconds=30),
            seq=2,
        ).model_copy(update={"agent_type": AgentType.CURSOR}),
    ]
    cur_hyd = hydrate_snapshot_from_events(cursor_legacy, agent_type="cursor")
    assert cur_hyd.last_call_input_tokens is None
    assert cur_hyd.compaction_count == 0
    assert cur_hyd.metering_unavailable is True

    # 3. MASO: ignore dropped=True and non-{post_llm_response, turn_end}; c1855fff 4 fake condenses -> 0 compactions.
    tr_maso = LiveEfficiencyTracker(session_id="c1855fff", agent_type="maso")
    tr_maso.observe_raw_record(
        {
            "type": "agent_end",
            "root_agent_id": "root",
            "data": {"agent_id": "root", "usage": {"prompt_tokens": 9_999_999}},
        },
        now_mono=1.0,
    )
    tr_maso.observe_raw_record(
        {
            "type": "post_llm_response",
            "root_agent_id": "root",
            "data": {"agent_id": "root", "dropped": True, "usage": {"prompt_tokens": 8_888_888}},
        },
        now_mono=2.0,
    )
    assert tr_maso.last_call_input_tokens is None

    for idx, toks in enumerate((180_000, 200_000, 220_000, 247_204)):
        tr_maso.observe_raw_record(
            {
                "type": "post_llm_response",
                "root_agent_id": "root",
                "data": {
                    "agent_id": "root",
                    "usage": {"prompt_tokens": toks, "cached_tokens": int(toks * 0.98)},
                },
            },
            now_mono=10.0 + idx * 30,
        )
        tr_maso.observe_raw_record(
            {"type": "context_condensed", "root_agent_id": "root", "data": {"agent_id": "root"}},
            now_mono=15.0 + idx * 30,
        )
    assert tr_maso.compaction_count == 0  # Tokens kept rising -> 0 effective compactions!

    # Strict AND gate: 20% drop of only 10K fails >=15K; 14% drop of 20K fails >=15%; 16% & 20K succeeds.
    tr_and = LiveEfficiencyTracker(session_id="and-gate", agent_type="maso")
    tr_and.record_single_call_usage(50_000, now_mono=1.0)
    tr_and.record_pending_compaction(now_mono=2.0)
    tr_and.record_single_call_usage(40_000, now_mono=3.0)  # 20% drop, but only 10K (<15K)
    assert tr_and.compaction_count == 0
    tr_and.record_single_call_usage(150_000, now_mono=10.0)
    tr_and.record_pending_compaction(now_mono=11.0)
    tr_and.record_single_call_usage(130_000, now_mono=12.0)  # 20K drop, but 13.3% (<15%)
    assert tr_and.compaction_count == 0
    tr_and.record_pending_compaction(now_mono=20.0)
    tr_and.record_single_call_usage(105_000, now_mono=21.0)  # 25K drop (19.2%) -> BOTH met!
    assert tr_and.compaction_count == 1

    # 4. Codex event_msg token_count + contextCompaction + Claude compact_boundary & 1h TTL detection.
    tr_codex = LiveEfficiencyTracker(session_id="cdx-1", agent_type="codex")
    tr_codex.observe_raw_record(
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 139_564, "cached_input_tokens": 138_800},
                    "model_context_window": 258_400,
                },
            },
        },
        now_mono=1.0,
    )
    assert tr_codex.last_call_input_tokens == 139_564
    assert tr_codex.snapshot().context_window == 258_400
    tr_codex.observe_raw_record(
        {
            "method": "item/completed",
            "params": {"item": {"id": "cmp-1", "type": "contextCompaction"}},
        },
        now_mono=5.0,
    )
    assert tr_codex.compaction_count == 1

    codex_adapter = CodexJsonlAdapter()
    ctx_cdx = NormalizeContext(
        session_id="cdx-1", tab_id="tab-cdx", agent_type=AgentType.CODEX, run_epoch=1, turn_id="t1"
    )
    cdx_evs = codex_adapter.normalize_line(
        {
            "method": "item/completed",
            "params": {"item": {"id": "cmp-1", "type": "contextCompaction"}},
        },
        ctx_cdx,
    )
    assert len(cdx_evs) == 1
    assert cdx_evs[0].type == AgentStreamEventType.STATUS
    assert cdx_evs[0].payload["provider_status"] == "context_compacted"

    claude_adapter = ClaudeJsonlAdapter()
    ctx_cl = NormalizeContext(
        session_id="cl-1", tab_id="tab-cl", agent_type=AgentType.CLAUDE, run_epoch=1, turn_id="t1"
    )
    cl_evs = claude_adapter.normalize_line(
        {"type": "system", "subtype": "compact_boundary"},
        ctx_cl,
    )
    assert len(cl_evs) == 1
    assert cl_evs[0].type == AgentStreamEventType.STATUS
    assert cl_evs[0].payload["provider_status"] == "context_compacted"

    tr_cl = LiveEfficiencyTracker(session_id="cl-1", agent_type="claude")
    tr_cl.observe_raw_record(
        {
            "type": "assistant",
            "message": {
                "model": "claude-opus-4-6",
                "usage": {
                    "input_tokens": 1_000,
                    "cache_read_input_tokens": 90_000,
                    "cache_creation_input_tokens": 9_000,
                    "cache_creation": {"ephemeral_1h_input_tokens": 9_000},
                },
            },
        },
        now_mono=1.0,
    )
    assert tr_cl.last_call_input_tokens == 100_000
    assert tr_cl.snapshot().cache_ttl_seconds == 3600.0


def test_p0_4_median_ttft_thinking_delta_approval_and_d8727d0c_outlier_replay() -> None:
    """P0-4: replay d8727d0c 57.6s outlier + parallel tools, THINKING_DELTA stop, MASO ttft_ms, Codex approval release."""
    # 1. Exact d8727d0c Turn 2 6-step replay: [8.625s, 57.595s, 0.052s, 0.110s, 0.058s, 7.572s].
    tr = LiveEfficiencyTracker(session_id="d8727d0c", agent_type="antigravity")
    tr.on_turn_started(now_mono=0.0, now_wall=1000.0)
    t = 0.0
    step_gaps = [8.625, 57.5954, 0.0523, 0.1098, 0.0578]
    for i, gap in enumerate(step_gaps):
        t += gap
        tr.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_STARTED,
                {"name": "run_command", "args": {"command": f"cmd-{i}"}},
                call_id=f"c-{i}",
            ),
            now_mono=t,
        )
        t += 0.01
        tr.observe_event(
            _ev(
                AgentStreamEventType.TOOL_CALL_COMPLETED, {"status": "completed"}, call_id=f"c-{i}"
            ),
            now_mono=t,
        )
    t += 7.5717
    tr.observe_event(_ev(AgentStreamEventType.TEXT_DELTA, {"text": "done"}), now_mono=t)
    snap = tr.snapshot(now_mono=t)
    assert snap.avg_recent_step_llm_ms is not None
    # Median of [52.3, 57.8, 109.8, 7571.7, 8625.0, 57595.4] = 3840.75 ms (~4s), NOT 12.3s!
    assert snap.avg_recent_step_llm_ms == pytest.approx(3840.75, abs=2.0)

    # 2. THINKING_DELTA stops TTFT timer so long thinking generation doesn't look like LLM wait.
    tr_th = LiveEfficiencyTracker(session_id="think", agent_type="antigravity")
    tr_th.on_turn_started(now_mono=0.0, now_wall=1000.0)
    tr_th.observe_event(_ev(AgentStreamEventType.THINKING_DELTA, {"text": "plan..."}), now_mono=2.5)
    # 30 seconds of thinking later, text arrives -> TTFT remains 2.5s!
    tr_th.observe_event(_ev(AgentStreamEventType.TEXT_DELTA, {"text": "answer"}), now_mono=32.5)
    assert tr_th.snapshot(now_mono=33.0).avg_recent_step_llm_ms == pytest.approx(2500.0)

    # 3. MASO native post_llm_response.ttft_ms overrides wall-clock estimate for the same step.
    tr_m = LiveEfficiencyTracker(session_id="maso-ttft", agent_type="maso")
    tr_m.on_turn_started(now_mono=0.0, now_wall=1000.0)
    tr_m.observe_event(_ev(AgentStreamEventType.TEXT_DELTA, {"text": "hi"}), now_mono=14.0)
    tr_m.observe_raw_record(
        {
            "type": "post_llm_response",
            "root_agent_id": "root",
            "data": {
                "agent_id": "root",
                "ttft_ms": 3100,
                "usage": {"prompt_tokens": 180_000, "cached_tokens": 175_000},
            },
        },
        now_mono=15.0,
    )
    assert tr_m.snapshot(now_mono=15.0).avg_recent_step_llm_ms == pytest.approx(3100.0)

    # 4. Codex request_user_input: APPROVAL_REQUIRED clears wait & APPROVAL_RESOLVED frees _open_calls.
    tr_q = LiveEfficiencyTracker(session_id="codex-q", agent_type="codex")
    tr_q.on_turn_started(now_mono=0.0, now_wall=1000.0)
    tr_q.observe_event(
        _ev(
            AgentStreamEventType.TOOL_CALL_STARTED,
            {"name": "request_user_input", "args": {}},
            call_id="q-1",
        ),
        now_mono=2.0,
    )
    tr_q.observe_event(
        _ev(AgentStreamEventType.APPROVAL_REQUIRED, {"tool_call_id": "q-1"}, call_id="q-1"),
        now_mono=2.1,
    )
    # Human takes 120s to answer -> APPROVAL_RESOLVED frees q-1 and re-arms wait at t=122.1.
    tr_q.observe_event(
        _ev(AgentStreamEventType.APPROVAL_RESOLVED, {"tool_call_id": "q-1"}, call_id="q-1"),
        now_mono=122.1,
    )
    assert not tr_q._open_calls
    tr_q.observe_event(_ev(AgentStreamEventType.TEXT_DELTA, {"text": "proceeding"}), now_mono=125.1)
    # Samples: [2000ms, 3000ms] -> median 2500ms (120s human wait excluded!).
    assert tr_q.snapshot(now_mono=126.0).avg_recent_step_llm_ms == pytest.approx(2500.0)

    # 5. Parallel tool calls sharing the same message_id record ONE latency sample.
    tr_par = LiveEfficiencyTracker(session_id="par", agent_type="claude")
    tr_par.on_turn_started(now_mono=0.0, now_wall=1000.0)
    e1 = _ev(
        AgentStreamEventType.TOOL_CALL_STARTED, {"name": "read_file"}, call_id="p1"
    ).model_copy(update={"message_id": "msg-batch-1"})
    e2 = _ev(
        AgentStreamEventType.TOOL_CALL_STARTED, {"name": "read_file"}, call_id="p2"
    ).model_copy(update={"message_id": "msg-batch-1"})
    tr_par.observe_event(e1, now_mono=3.0)
    tr_par.observe_event(
        _ev(AgentStreamEventType.TOOL_CALL_COMPLETED, {}, call_id="p1"), now_mono=3.05
    )
    tr_par.observe_event(e2, now_mono=3.10)
    assert tr_par.snapshot(now_mono=3.2).step_latency_sample_count == 1


def test_p1_model_context_profiles_and_four_state_banner_d8727d0c() -> None:
    """P1-1 & P1-2: model profile registry and 4-state banner accurately classify d8727d0c (311K, 97.2% cache)."""
    from claude_hub.services.model_context_profiles import resolve_model_context_profile

    p_gem = resolve_model_context_profile("antigravity", "gemini-4-neon-xhigh")
    assert p_gem.context_window == 1_000_000
    assert p_gem.price_cliff_tokens == 200_000
    assert p_gem.cache_ttl_seconds == 1200.0

    p_cl46 = resolve_model_context_profile(
        "claude", "claude-opus-4-6", detected_cache_ttl_seconds=3600.0
    )
    assert p_cl46.context_window == 1_000_000
    assert p_cl46.price_cliff_tokens is None
    assert p_cl46.cache_ttl_seconds == 3600.0

    p_cl45 = resolve_model_context_profile("claude", "claude-sonnet-4-5")
    assert p_cl45.price_cliff_tokens == 200_000
    assert p_cl45.cache_ttl_seconds == 1200.0
    assert (
        resolve_model_context_profile("claude", "claude-opus-4-20250514").price_cliff_tokens
        == 200_000
    )
    assert resolve_model_context_profile("claude", "claude-opus-5").price_cliff_tokens is None
    assert resolve_model_context_profile("claude", "claude-opus-5").context_window == 1_000_000

    p_cdx = resolve_model_context_profile("codex", "gpt-6.3-astra")
    assert p_cdx.context_window == 272_000
    assert p_cdx.price_cliff_tokens == 272_000
    assert p_cdx.cache_ttl_seconds == 1800.0

    p_sol = resolve_model_context_profile("codex", "gpt-6.2-sol")
    assert p_sol.context_window == 500_000
    assert p_sol.price_cliff_tokens == 272_000

    p_unk = resolve_model_context_profile("claude", "evo_server/20b")
    assert p_unk.context_window == 200_000
    assert p_unk.price_cliff_tokens is None
    assert p_unk.cache_ttl_seconds == 1200.0

    # d8727d0c Turn 2: 311K, 97.2% cache, ~3.84s median TTFT -> mild price_cliff_crossed warning, NOT context_heavy_slow!
    d87_snap = EfficiencySnapshot(
        last_call_input_tokens=310_851,
        last_call_cache_hit_ratio=0.972,
        compaction_count=0,
        avg_recent_step_llm_ms=3_840.8,
        baseline_step_llm_ms=2_851.6,
        idle_seconds=12.0,
        last_activity_wall_at=1_800_000_000.0,
        cache_ttl_seconds=1200.0,
        step_latency_sample_count=6,
        model="gemini-4-neon-xhigh",
        context_window=1_000_000,
    )
    d87_dict = d87_snap.to_dict()
    assert d87_dict["last_activity_wall_at"] == 1_800_000_000.0
    assert d87_dict["cache_ttl_seconds"] == 1200.0

    d87_banner = evaluate_main_chat_banner(d87_snap, profile=p_gem)
    assert d87_banner.should_show is True
    assert d87_banner.reason == "price_cliff_crossed"
    assert d87_banner.severity == "warning"
    assert "311K" in d87_banner.headline
    assert "200K 阶梯计价线" in d87_banner.headline
    assert "97%" in d87_banner.headline

    # Poor cache hit (<60%) on heavy context triggers high-severity context_heavy_slow.
    poor_cache_banner = evaluate_main_chat_banner(
        EfficiencySnapshot(
            last_call_input_tokens=220_000,
            last_call_cache_hit_ratio=0.42,
            avg_recent_step_llm_ms=4_000.0,
            idle_seconds=5.0,
        ),
        profile=p_gem,
    )
    assert poor_cache_banner.should_show is True
    assert poor_cache_banner.reason == "context_heavy_slow"
    assert poor_cache_banner.severity == "high"

    # Claude 4.6 1M with detected 1h TTL at 220K & 25m idle stays hidden (no 5m/20m false alarm).
    cl_healthy = evaluate_main_chat_banner(
        EfficiencySnapshot(
            last_call_input_tokens=220_000,
            last_call_cache_hit_ratio=0.98,
            avg_recent_step_llm_ms=4_000.0,
            idle_seconds=25 * 60.0,
            cache_ttl_seconds=3600.0,
        ),
        profile=p_cl46,
    )
    assert cl_healthy.should_show is False

    # Low-tool 1-sample relative slowdown (12s vs 5s baseline): 1 turn hidden, 2 consecutive turns trigger.
    low_sample_1 = evaluate_main_chat_banner(
        EfficiencySnapshot(
            last_call_input_tokens=160_000,
            avg_recent_step_llm_ms=12_000.0,
            baseline_step_llm_ms=5_000.0,
            step_latency_sample_count=1,
            consecutive_slow_turns=1,
        )
    )
    assert low_sample_1.should_show is False
    low_sample_2 = evaluate_main_chat_banner(
        EfficiencySnapshot(
            last_call_input_tokens=160_000,
            avg_recent_step_llm_ms=12_000.0,
            baseline_step_llm_ms=5_000.0,
            step_latency_sample_count=1,
            consecutive_slow_turns=2,
        )
    )
    assert low_sample_2.should_show is True
    assert low_sample_2.reason == "context_heavy_slow"


@pytest.mark.asyncio
async def test_p0_p1_efficiency_endpoint_hydrated_d8727d0c_and_sessioncore_deferred_ttft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify GET /api/tabs/{id}/efficiency hydrates via projection for d8727d0c and SessionCore defers first-step TTFT."""
    monkeypatch.setenv("CLAUDE_HUB_RUNTIME_HOME", str(tmp_path))
    from claude_hub.models import ManagedSession, ManagedSessionStatus, WorkspaceSessionRole
    from claude_hub.services.agent_stream.providers.session import SessionCore
    from claude_hub.services.agent_stream.store import AgentStreamStore

    # 1. Hydrated GET /api/tabs/d8727d0c/efficiency with NO live tailer.
    store = AgentStreamStore("terminal-tabs", "terminal-tab-d8727d0c")
    t_now = datetime.now(timezone.utc)
    await store.replace_all(
        [
            _ev(
                AgentStreamEventType.TURN_STARTED,
                {"summary": "audit 130b master"},
                turn_id="t2",
                created_at=t_now - timedelta(seconds=60),
                seq=1,
            ).model_copy(update={"agent_type": AgentType.ANTIGRAVITY}),
            _ev(
                AgentStreamEventType.TURN_COMPLETED,
                {
                    "status": "completed",
                    "model": "gemini-4-neon-xhigh",
                    "usage": {
                        "input": 2_400_000,
                        "last_call_input_tokens": 310_851,
                        "last_call_cache_hit_ratio": 0.972,
                        "effective_compaction_count": 0,
                        "recent_step_ttft_ms": 3840.8,
                        "baseline_step_ttft_ms": 2851.6,
                    },
                },
                turn_id="t2",
                created_at=t_now - timedelta(seconds=10),
                seq=2,
            ).model_copy(update={"agent_type": AgentType.ANTIGRAVITY}),
        ]
    )

    tab_d87 = TerminalTab(
        id="d8727d0c",
        name="130b master可行性 (续)",
        port=0,
        created_at=t_now - timedelta(minutes=30),
        is_active=True,
        cwd=str(tmp_path),
        agent_type=AgentType.ANTIGRAVITY,
        session_kind=SessionKind.CHAT,
        chat_mode=ChatMode.DEFAULT,
        target=ExecutionTarget.LOCAL,
        solo_mode=True,
    )
    empty_tailer_mgr = MagicMock()
    empty_tailer_mgr.get_tailer = MagicMock(return_value=None)

    app = FastAPI()
    app.include_router(tabs_router)
    app.dependency_overrides[get_current_user] = lambda: User(
        open_id="local", name="Tester", email="tester@example.com"
    )
    with (
        patch("claude_hub.api.tabs.ttyd_manager.get_tab", return_value=tab_d87),
        patch("claude_hub.api.tabs._get_tab_tailer_manager", return_value=empty_tailer_mgr),
        patch.object(
            AgentStreamStore,
            "read_conversation_tail",
            side_effect=AssertionError("must never call read_conversation_tail for /efficiency"),
        ),
    ):
        with TestClient(app) as client:
            res = client.get("/api/tabs/d8727d0c/efficiency")
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["snapshot"]["last_call_input_tokens"] == 310_851
            assert body["snapshot"]["last_call_cache_hit_ratio"] == pytest.approx(0.972)
            assert body["snapshot"]["avg_recent_step_llm_ms"] == pytest.approx(3840.8)
            assert body["snapshot"]["cache_ttl_seconds"] == 1200.0
            assert body["snapshot"]["last_activity_wall_at"] is not None
            assert body["banner"]["should_show"] is True
            assert body["banner"]["reason"] == "price_cliff_crossed"
            assert body["banner"]["severity"] == "warning"

    # 2. SessionCore.send_message defers _llm_wait_started_at until AFTER _send_text.
    class _DeferredTimingSession(SessionCore):
        wait_armed_during_prefix: Optional[bool] = None
        wait_armed_during_send: Optional[bool] = None

        @property
        def _runtime(self) -> Any:
            rt = MagicMock()
            rt.wrap_runtime_guidance.return_value = lambda text, **_kw: text
            return rt

        def _build_command(self) -> List[str]:
            return ["echo"]

        async def start(self) -> None:
            self._started = True

        async def stop(self) -> None:
            self._started = False

        def _invalidate_stdout_stream(self) -> None:
            pass

        async def _terminate_process(self, *, reason: str = "unspecified") -> None:
            pass

        async def _with_first_turn_prefixes(self, text: str) -> tuple[str, bool]:
            self.wait_armed_during_prefix = (
                self._efficiency_tracker._llm_wait_started_at is not None
            )
            return text, False

        async def _send_text(self, text: str) -> None:
            self.wait_armed_during_send = self._efficiency_tracker._llm_wait_started_at is not None

    ms = ManagedSession(
        id="terminal-tab-defer",
        workspace_id="terminal-tabs",
        tab_id="defer",
        title="defer",
        role=next(iter(WorkspaceSessionRole)),
        status=next(iter(ManagedSessionStatus)),
        workspace_path=str(tmp_path),
        tmux_session="tmux-defer",
        agent_type=AgentType.CLAUDE,
        session_kind=SessionKind.CHAT,
        created_at=t_now,
        updated_at=t_now,
    )
    sess = _DeferredTimingSession(ms)
    await sess.send_message("hello", [])
    assert sess.wait_armed_during_prefix is False
    assert sess.wait_armed_during_send is False
    assert sess._efficiency_tracker._llm_wait_started_at is not None
